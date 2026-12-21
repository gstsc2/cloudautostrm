"""追剧/转存任务 HTTP 路由薄装配层（Batch C1 拆薄：业务下沉至 task_share_preview / task_stream_runner / task_drama_ops）。"""

from __future__ import annotations

import logging
from typing import Literal

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.routes.resource_search import run_manual_search
from app.core.deps import CurrentUser, get_current_user, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.errors import bad_request
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import SessionLocal, get_db
from app.extensions.runtime.task_executor import TaskExecutor
from app.extensions.runtime.task_scheduler import task_scheduler_manager
from app.schemas.resource_search import TaskSuggestionListOut, TaskSuggestionVerifyIn, TaskSuggestionVerifyOut
from app.schemas.task import (
    EpisodeSlotConflictsOut,
    SavepathSnapshotSyncOut,
    StopCompletedDramaTasksOut,
    TaskCreateIn as BaseTaskCreateIn,
    TaskExecutionOut,
    TaskGapFillConfigUpdateIn,
    TaskGapFillOut,
    TaskOut as BaseTaskOut,
    TaskShareUrlActivateIn,
    TaskShareUrlsCheckIn,
    TaskShareUrlsCheckItemOut,
    TaskShareUrlsCheckOut,
    TaskStatusIn,
    TaskUpdateIn as BaseTaskUpdateIn,
)
from app.schemas.task_browse import (
    DriveBrowseIn,
    DriveBrowseOut,
    DriveMkdirIn,
    DriveMkdirOut,
    SharePreviewBatchIn,
    SharePreviewBatchOut,
    SharePreviewIn as BaseSharePreviewIn,
    SharePreviewOut,
)
from app.schemas.task_magic_regex import MagicRegexOut, MagicRegexRuleOut
from app.schemas.task_repair import RepairBannedTasksOut
from app.schemas.task_scheduler import TaskSchedulerSettingOut, TaskSchedulerSettingUpdateIn
from app.schemas.drama_slot_cutover import (
    SlotCutoverConfirmIn, SlotCutoverConfirmOut, SlotCutoverPreviewOut,
    SlotCutoverRollbackIn, SlotCutoverRollbackOut, SlotCutoverStatusOut,
)
from app.services import audit, drama_slot_cutover
from app.services.drama_share_autoupdate import trigger_async_auto_search_for_task
from app.services.drama_share_repair import repair_banned_drama_tasks
from app.services.drive_browse import browse_drive_directory
from app.services.magic_regex import list_enabled_effective_rules_for_picker
from app.services.share_preview_batch import cache_clear as _preview_batch_cache_clear
from app.services.share_preview_batch import preview_share_batch
from app.services.task_drama_ops import (
    activate_task_shareurl_checked,
    build_drama_progress_summary,
    clone_existing_task,
    derive_is_ended as _derive_is_ended,
    fetch_task_suggestions_view,
    flush_pending_quality_wait,
    get_active_account as _get_active_account,
    list_tasks_enriched,
    mkdir_for_task_drive,
    pick_any_default_account as _pick_any_default_account,
    pick_default_account_name as _pick_default_account_name,
    rollback_task_shareurl,
    stop_completed_drama_tasks,
    sync_drama_savepath_snapshots,
    task_out as _base_task_out,
    tmdb_lang_pair as _tmdb_lang_pair,
    verify_task_suggestions_view,
)
from app.services.task_scheduler import get_or_create_task_scheduler_setting, update_task_scheduler_setting
from app.services.task_share_links import check_task_share_links, load_share_links, promote_link
from app.services.task_share_preview import (
    bool_is_dir as _bool_is_dir,
    merge_shareurl_passcode as _merge_shareurl_passcode,
    pick_children_count as _pick_children_count,
    pick_fid as _pick_fid,
    pick_fid_token as _pick_fid_token,
    pick_name as _pick_name,
    pick_size as _pick_size,
    pick_updated_at as _pick_updated_at,
    preview_share_link,
)
from app.services.task_stream_runner import (
    run_all_drama_tasks,
    run_single_task,
    stream_run_all_drama_tasks,
    stream_run_task,
    stream_run_task_by_payload,
)
from app.services.task_transfer_plan import plan_drama_task_transfer, plan_drama_task_transfer_short_session
from app.services.tasks import (
    create_task, delete_task, get_task, list_task_executions, set_task_enabled,
    skip_drama_background_jobs, trigger_async_initial_run_for_task, update_task,
)

from app.api.routes.tmdb_episode_groups import EpisodeFields
from app.services.monitor_organize.episode_groups import ordered_tasks_out


class TaskCreateIn(EpisodeFields, BaseTaskCreateIn):
    pass


class TaskUpdateIn(EpisodeFields, BaseTaskUpdateIn):
    pass


class TaskOut(EpisodeFields, BaseTaskOut):
    pass


class SharePreviewIn(EpisodeFields, BaseSharePreviewIn):
    pass


def _set_episode_order(task, payload):
    if payload.model_fields_set.intersection({"episode_order_mode", "tmdb_episode_group_id"}):
        task.episode_order_mode = payload.episode_order_mode
        task.tmdb_episode_group_id = payload.tmdb_episode_group_id


def _task_out(db, task):
    data = _base_task_out(db, task).model_dump()
    return TaskOut(**data, episode_order_mode=task.episode_order_mode, tmdb_episode_group_id=task.tmdb_episode_group_id)


router = APIRouter()
_ORIG_SESSION_LOCAL = SessionLocal


def _custom_session_factory():
    """仅在测试 monkeypatch `tasks_route.SessionLocal` 时透传自定义工厂，生产路径统一走 session_scope。"""
    return SessionLocal if SessionLocal is not _ORIG_SESSION_LOCAL else None


def _share_preview_batch_cache_clear() -> None:
    _preview_batch_cache_clear()


def _scheduler_out(item) -> TaskSchedulerSettingOut:
    return TaskSchedulerSettingOut(enabled=item.enabled, crontab=item.crontab, timezone=item.timezone)


@router.get("/magic-regex", response_model=MagicRegexOut, dependencies=[Depends(require_permissions(TASK_READ))])
def list_magic_regex(db: Session = Depends(get_db)) -> MagicRegexOut:
    rules = [
        MagicRegexRuleOut(key=item["key"], label=item.get("label"), pattern=item.get("pattern") or "", replace=item.get("replace") or "")
        for item in list_enabled_effective_rules_for_picker(db)
    ]
    return MagicRegexOut(rules=rules)


@router.get("/suggestions", response_model=TaskSuggestionListOut, dependencies=[Depends(require_permissions_scoped(TASK_READ))])
async def get_task_suggestions(
    request: Request,
    q: str = "",
    d: int = 0,
    drive_type: str = "",
    drive_types: str = "",
    sources: str = "",
    refresh: bool = False,
    force: bool = False,
    tmdb_id: int | None = Query(default=None, ge=1),
    media_type: str = "",
    season: int | None = Query(default=None, ge=1, le=50),
) -> TaskSuggestionListOut:
    return await run_manual_search(
        request, fetch_task_suggestions_view, db=None,
        q=q,
        d=d,
        drive_type=drive_type,
        drive_types=drive_types,
        sources=sources,
        refresh=refresh,
        force=force,
        tmdb_id=tmdb_id,
        media_type=media_type,
        season=season,
    )


@router.post("/suggestions/verify", response_model=TaskSuggestionVerifyOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_verify_task_suggestions(payload: TaskSuggestionVerifyIn, db: Session = Depends(get_db)) -> TaskSuggestionVerifyOut:
    return verify_task_suggestions_view(db, payload)


@router.get("", response_model=list[TaskOut], dependencies=[Depends(require_permissions(TASK_READ))])
def get_tasks(
    page: int | None = Query(default=None, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=200),
    q: str | None = None,
    enabled: bool | None = None,
    executions_limit: int = Query(default=3, ge=0, le=20),
    include_run_log: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    rows = list_tasks_enriched(
        db,
        page=page,
        page_size=page_size,
        q=q,
        enabled=enabled,
        executions_limit=executions_limit,
        include_run_log=include_run_log, output_model=TaskOut,
    )
    return rows


@router.post("/run-all", dependencies=[Depends(require_permissions(TASK_RUN))])
def post_run_all_drama_tasks(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """顺序执行全部已启用的追剧任务（与前端 runAllDramaTasks 对齐）。"""
    return run_all_drama_tasks(
        db,
        actor_user_id=current.user.id,
        actor_username=current.user.username,
        client_ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        session_factory=_custom_session_factory(),
    )


@router.post("/run-all/stream", dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_run_all_drama_tasks_stream(
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """流式顺序执行全部已启用的追剧任务（SSE 输出进度与日志）。"""
    return stream_run_all_drama_tasks(
        actor_user_id=int(getattr(current.user, "id", 0) or 0),
        actor_username=str(getattr(current.user, "username", "") or "") or None,
        client_ip=get_client_ip(request),
        session_factory=_custom_session_factory(),
    )


@router.post("/drama/stop-completed", response_model=StopCompletedDramaTasksOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_stop_completed_drama_tasks(request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    return stop_completed_drama_tasks(
        db,
        actor_user_id=current.user.id,
        client_ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.post("/drama/savepath-snapshots/sync", response_model=SavepathSnapshotSyncOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_sync_drama_savepath_snapshots(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return sync_drama_savepath_snapshots(
        db,
        actor_user_id=current.user.id,
        client_ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.post("", response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_task(request: Request, payload: TaskCreateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = create_task(db, **payload.model_dump())
    _set_episode_order(task, payload)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.create",
        target_type="task",
        target_id=str(task.id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(task)
    if task.task_type == "drama" and task.enabled:
        if task.shareurl.strip():
            trigger_async_initial_run_for_task(int(task.id), task_name=task.taskname)
        else:
            trigger_async_auto_search_for_task(int(task.id), action="initial_backfill", trigger="auto", task_name=task.taskname)
    if task.task_type == "drama" and not skip_drama_background_jobs():
        try:
            from app.services.notifications.task_notify import notify_drama_task_added_async

            notify_drama_task_added_async(int(task.id))
        except Exception as notify_exc:
            logger.debug("新增追剧通知派发跳过 task_id=%s err=%s", task.id, notify_exc)
    return _task_out(db, task)


class TaskAutoSearchIn(BaseModel):
    confirm: bool = False


@router.post("/{task_id:int}/auto-search", status_code=202, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_task_auto_search(
    request: Request,
    task_id: int,
    payload: TaskAutoSearchIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-064 / F-073 / R2-80 / R2-85: 异步触发指定追剧任务的全网盘自动搜源并立即返回 202，必须显式 confirm=true。"""
    if payload is None or not bool(payload.confirm):
        raise bad_request("AUTO_SEARCH_CONFIRM_REQUIRED", "触发自动搜源必须显式传入 confirm=true")
    task = get_task(db, task_id)
    res = trigger_async_auto_search_for_task(
        int(task.id),
        action="manual_search",
        trigger="manual",
        task_name=task.taskname,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.auto_search",
        target_type="task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"queued={bool(res.get('queued'))} already_running={bool(res.get('already_running'))}",
    )
    db.commit()
    return res


@router.post("/{task_id:int}/quality/flush-pending", dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_flush_pending_quality_wait(
    request: Request,
    task_id: int,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """v2.59.0 Stage 1: 不等高画质延迟窗口，立刻转存当前挂起版本（force_bypass_quality_wait=True）。"""
    return flush_pending_quality_wait(
        task_id=task_id,
        actor_user=current.user,
        client_ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        session_factory=_custom_session_factory(),
    )


@router.post("/{task_id:int}/plan-transfer", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def post_task_plan_transfer(
    task_id: int,
    _current: CurrentUser = Depends(get_current_user_scoped),
):
    """F-087 / v3.3.1: 订阅/追剧任务只读转存预演（短会话，不落盘、不建目录，支持零链接纯只读候选预演）。"""
    return plan_drama_task_transfer_short_session(task_id, session_factory=_custom_session_factory())


@router.patch("/{task_id:int}", response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task(request: Request, task_id: int, payload: TaskUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = update_task(db, task_id, **payload.model_dump(exclude_unset=True))
    _set_episode_order(task, payload)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.update",
        target_type="task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.patch("/{task_id:int}/status", response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task_status(request: Request, task_id: int, payload: TaskStatusIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = set_task_enabled(db, task_id, payload.enabled)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.status",
        target_type="task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"enabled={payload.enabled}",
    )
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.delete("/{task_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_task_by_id(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    delete_task(db, task_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.delete",
        target_type="task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return {"ok": True}


class TaskBatchActionIn(BaseModel):
    action: Literal["enable", "pause", "delete"]
    task_ids: list[int] = Field(default_factory=list, min_length=1, max_length=200)


@router.post("/batch", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_batch_task_action(
    request: Request,
    payload: TaskBatchActionIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.39.13: 追剧任务多选批量启用/暂停/删除，逐项汇报成功与失败清单。"""
    ok_ids: list[int] = []
    failed: list[dict[str, object]] = []
    seen: set[int] = set()
    for raw_id in payload.task_ids:
        tid = int(raw_id)
        if tid in seen:
            continue
        seen.add(tid)
        try:
            if payload.action == "enable":
                set_task_enabled(db, tid, True)
            elif payload.action == "pause":
                set_task_enabled(db, tid, False)
            elif payload.action == "delete":
                delete_task(db, tid)
            ok_ids.append(tid)
        except Exception as exc:
            failed.append({"id": tid, "error": str(exc)})
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=f"task.batch.{payload.action}",
        target_type="task",
        target_id=",".join(str(i) for i in ok_ids[:20]),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=len(failed) == 0,
        detail=f"ok={len(ok_ids)} failed={len(failed)}",
    )
    db.commit()
    return {"ok": len(failed) == 0, "action": payload.action, "ok_ids": ok_ids, "failed": failed, "total": len(seen)}


@router.post("/{task_id:int}/clone", response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_clone_task(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    """v2.9.0: 一键克隆任务（默认停用并带「- 副本」后缀，跳过 shareurl 防重拦截）。"""
    original = get_task(db, task_id)
    cloned = clone_existing_task(
        db,
        task_id=task_id,
        actor_user_id=current.user.id,
        client_ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    task = get_task(db, cloned.id)
    task.episode_order_mode, task.tmdb_episode_group_id = original.episode_order_mode, original.tmdb_episode_group_id
    db.commit()
    return _task_out(db, task)


@router.get(
    "/{task_id:int}/executions",
    response_model=list[TaskExecutionOut],
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_task_executions(
    task_id: int,
    limit: int = Query(default=20, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """返回单个追剧任务的近期执行记录（供追剧卡片左下角日志弹窗使用）。"""
    return list_task_executions(db, task_id, limit=limit)


@router.post("/{task_id:int}/run", response_model=TaskExecutionOut, dependencies=[Depends(require_permissions(TASK_RUN))])
def post_run_task(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    return run_single_task(
        db,
        task_id=task_id,
        actor_user=current.user,
        client_ip=get_client_ip(request),
        session_factory=_custom_session_factory(),
    )


@router.post("/{task_id:int}/run/stream", dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_run_task_stream(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user_scoped)):
    return stream_run_task(
        task_id=task_id,
        actor_user_id=int(getattr(current.user, "id", 0) or 0),
        actor_username=str(getattr(current.user, "username", "") or "") or None,
        client_ip=get_client_ip(request),
        session_factory=_custom_session_factory(),
    )


@router.post("/run/stream", dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_run_task_stream_by_payload(request: Request, payload: TaskCreateIn, current: CurrentUser = Depends(get_current_user_scoped)):
    return stream_run_task_by_payload(
        payload=payload,
        actor_user_id=int(getattr(current.user, "id", 0) or 0),
        actor_username=str(getattr(current.user, "username", "") or "") or None,
        client_ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        session_factory=_custom_session_factory(),
    )


@router.get("/scheduler", response_model=TaskSchedulerSettingOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_task_scheduler_setting(db: Session = Depends(get_db)):
    setting = get_or_create_task_scheduler_setting(db)
    db.commit()
    db.refresh(setting)
    return _scheduler_out(setting)


@router.patch("/scheduler", response_model=TaskSchedulerSettingOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task_scheduler_setting(request: Request, payload: TaskSchedulerSettingUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    setting = update_task_scheduler_setting(db, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.scheduler.update",
        target_type="task_scheduler_setting",
        target_id=str(setting.id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(setting)
    task_scheduler_manager.reload()
    return _scheduler_out(setting)


@router.post("/repair-banned", response_model=RepairBannedTasksOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_repair_banned_tasks(db: Session = Depends(get_db)) -> RepairBannedTasksOut:
    result = repair_banned_drama_tasks(db)
    return RepairBannedTasksOut(**(result or {}))


@router.post("/{task_id:int}/shareurls/check", response_model=TaskShareUrlsCheckOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_check_task_shareurls(
    request: Request,
    task_id: int,
    payload: TaskShareUrlsCheckIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = get_task(db, task_id)
    results = check_task_share_links(db, task, shareurls=(payload.shareurls if payload is not None else None))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.shareurls_check",
        target_type="task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"checked={len(results)}, valid={sum(1 for x in results if x['ok'])}",
    )
    db.commit()
    return TaskShareUrlsCheckOut(items=[TaskShareUrlsCheckItemOut(**x) for x in results])


@router.post("/{task_id:int}/shareurls/activate", response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_activate_task_shareurl(request: Request, task_id: int, payload: TaskShareUrlActivateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    return activate_task_shareurl_checked(
        db,
        task_id=task_id,
        shareurl=payload.shareurl,
        actor_user_id=current.user.id,
        client_ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        expected_binding_version=payload.expected_binding_version,
        manual_override_work=payload.manual_override_work,
        learn_alias=payload.learn_alias,
    )


@router.post("/{task_id:int}/shareurl/rollback", response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_rollback_task_shareurl(
    request: Request,
    task_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """T4 (R2-111): 一键回滚任务主链接至上次换链前的旧主链（优先读取 extra.auto_search.last_switch_diff.old.shareurl）。"""
    output = rollback_task_shareurl(
        db,
        task_id=task_id,
        actor_user_id=current.user.id,
        client_ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return ordered_tasks_out(db, [output])[0]


@router.post("/share/preview", response_model=SharePreviewOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_share_preview(payload: SharePreviewIn, db: Session = Depends(get_db)):
    return preview_share_link(payload, db=db)


@router.post("/share/preview-batch", response_model=SharePreviewBatchOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_share_preview_batch(payload: SharePreviewBatchIn, db: Session = Depends(get_db)):
    out, changed = preview_share_batch(db, payload)
    if changed:
        db.commit()
    return out


@router.post("/drive/browse", response_model=DriveBrowseOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_drive_browse(payload: DriveBrowseIn, db: Session = Depends(get_db)):
    return browse_drive_directory(db, payload)


@router.post("/drive/mkdir", response_model=DriveMkdirOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_drive_mkdir(payload: DriveMkdirIn, db: Session = Depends(get_db)):
    return mkdir_for_task_drive(db, payload)


def _cutover_no_options(request: Request):
    if request.query_params:
        raise bad_request("VALIDATION_ERROR", "切流接口不支持额外参数")


@router.get("/{task_id:int}/slot-cutover/preview", response_model=SlotCutoverPreviewOut,
            dependencies=[Depends(require_permissions_scoped(TASK_READ)), Depends(_cutover_no_options)])
def preview_slot_cutover(task_id: int, db: Session = Depends(get_db)):
    return drama_slot_cutover.preview_slot_cutover(db, task_id)


@router.get("/{task_id:int}/slot-cutover/status", response_model=SlotCutoverStatusOut,
            dependencies=[Depends(require_permissions_scoped(TASK_READ)), Depends(_cutover_no_options)])
def slot_cutover_status(task_id: int, db: Session = Depends(get_db)):
    return drama_slot_cutover.get_slot_cutover_status(db, task_id)


@router.post("/{task_id:int}/slot-cutover/confirm", response_model=SlotCutoverConfirmOut,
             dependencies=[Depends(require_permissions_scoped(TASK_WRITE)), Depends(_cutover_no_options)])
def confirm_slot_cutover(task_id: int, payload: SlotCutoverConfirmIn, db: Session = Depends(get_db)):
    return drama_slot_cutover.confirm_slot_cutover(db, task_id, payload)


@router.post("/{task_id:int}/slot-cutover/rollback", response_model=SlotCutoverRollbackOut,
             dependencies=[Depends(require_permissions_scoped(TASK_WRITE)), Depends(_cutover_no_options)])
def rollback_slot_cutover(task_id: int, payload: SlotCutoverRollbackIn, db: Session = Depends(get_db)):
    return drama_slot_cutover.rollback_slot_cutover(db, task_id, payload)


@router.get("/{task_id:int}/slot-conflicts", response_model=EpisodeSlotConflictsOut,
            dependencies=[Depends(require_permissions(TASK_READ))])
def get_episode_slot_conflicts(
    task_id: int,
    cursor: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    include_diagnostics: bool = Query(False),
    db: Session = Depends(get_db),
):
    """分页查看追剧分集核验结果，包括原任务已不存在的记录；可选附带只读诊断预览。"""
    from app.services.drama_slot_v2_conflicts import conflict_page

    return conflict_page(db, task_id, cursor, limit, include_diagnostics=include_diagnostics)


@router.get("/progress-summary", dependencies=[Depends(require_permissions(TASK_READ))])
def get_drama_progress_summary(db: Session = Depends(get_db)):
    """F-045: 追剧进度视图汇总（基于媒体库真实缓存计算已入库集数、缺集明细与版本计数）。"""
    return build_drama_progress_summary(db)


@router.get("/{task_id:int}/gap-fill", response_model=TaskGapFillOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_task_gap_fill_status(task_id: int, db: Session = Depends(get_db)):
    """只读查看单个 115 追剧任务的缺集明细、4 态进度与大白话迟滞原因（零数据库写入）。"""
    from app.services.drama_gap_fill import inspect_task_episode_gaps

    task = get_task(db, task_id)
    return inspect_task_episode_gaps(db, task)


@router.patch("/{task_id:int}/gap-fill", response_model=TaskGapFillOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task_gap_fill_config(
    request: Request,
    task_id: int,
    payload: TaskGapFillConfigUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """显式配置单个 115 追剧任务的单集漏集自动补全开关与策略参数（严格布尔校验）。"""
    from app.services.drama_gap_fill import inspect_task_episode_gaps, set_task_gap_fill_config

    task = get_task(db, task_id)
    try:
        updated_cfg = set_task_gap_fill_config(
            db,
            int(task.id),
            enabled=payload.enabled,
            search_budget_per_run=payload.search_budget_per_run,
            search_backoff_minutes=payload.search_backoff_minutes,
            allow_low_quality_after_deadline=payload.allow_low_quality_after_deadline,
            target_quality=payload.target_quality,
            wait_max_hours=payload.wait_max_hours,
            wait_cutoff_time=payload.wait_cutoff_time,
            min_episode=payload.min_episode,
            max_episode=payload.max_episode,
            commit=False,
        )
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.gap_fill.update",
        target_type="task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"enabled={updated_cfg.get('enabled')} budget={updated_cfg.get('search_budget_per_run')}",
    )
    db.commit()
    db.refresh(task)
    return inspect_task_episode_gaps(db, task)
