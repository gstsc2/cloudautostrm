import json
import logging
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps.long_task import long_task
from app.core.deps import CurrentUser, get_current_user, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.errors import ApiError
from app.core.permissions import SYNC_READ, SYNC_RUN, SYNC_WRITE
from app.db.session import get_db
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.sync_executor import SyncExecutor
from app.models.drive_account import DriveAccount
from app.models.sync_execution import SyncExecution
from app.models.sync_execution_file import SyncExecutionFile
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.schemas.task_browse import DriveBrowseIn, DriveBrowseOut
from app.schemas.sync_execution_files import SyncExecutionFileOut, SyncExecutionFilePageOut
from app.schemas.sync_task import SyncCancelIn, SyncExecutionOut, SyncRunIn, SyncTaskCreateIn, SyncTaskOut, SyncTaskUpdateIn
from app.schemas.path_browse import PathBrowseIn, PathBrowseItemOut, PathBrowseOut, PathBrowsePathOut
from app.services import audit
from app.services.drive_browse import browse_drive_directory
from app.services.sync_stream_runner import stream_run_sync_task, stream_sync_task_log
from app.services.sync_tasks import (
    browse_local_dir,
    coerce_netdisk_path_to_base,
    create_sync_task,
    delete_sync_task,
    get_sync_task,
    get_netdisk_sync_base_path,
    list_sync_execution_files_page,
    list_sync_executions,
    list_sync_tasks,
    update_sync_task,
    validate_netdisk_sync_account,
)
from app.services.sync_execution_recovery import refresh_running_sync_execution


logger = logging.getLogger(__name__)
router = APIRouter()


def _parse_min_started_at(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    except Exception:
        raise ApiError(code="SYNC_EXECUTION_STARTED_AT_INVALID", message="started_at 参数无效", http_status=400)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _build_account_map(db: Session, rows: list[SyncTask]) -> dict[int, dict[str, object]]:
    account_ids: set[int] = set()
    for item in rows:
        for raw in (getattr(item, "source_account_id", None), getattr(item, "target_account_id", None)):
            try:
                if raw is not None:
                    account_ids.add(int(raw))
            except (TypeError, ValueError) as exc:
                logger.debug("skip invalid sync_task account_id=%r: %s", raw, exc)
                continue
    if not account_ids:
        return {}
    accounts = db.execute(select(DriveAccount).where(DriveAccount.id.in_(sorted(account_ids)))).scalars().all()
    return {
        int(item.id): {
            "account_id": int(item.id),
            "account_name": str(getattr(item, "name", "") or "").strip() or None,
            "drive_type": str(getattr(item, "drive_type", "") or "").strip() or None,
        }
        for item in accounts
    }


def _endpoint_out(tp: str, path: str, account_id: int | None, account_map: dict[int, dict[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {"type": tp, "path": path}
    if tp != "netdisk":
        return out
    info = account_map.get(int(account_id or 0), {}) if account_id is not None else {}
    out["account_id"] = int(account_id) if account_id is not None else None
    out["account_name"] = info.get("account_name")
    out["drive_type"] = info.get("drive_type")
    return out


def _task_out(item: SyncTask, *, drama_task_uids: list[str] | None = None, account_map: dict[int, dict[str, object]] | None = None) -> SyncTaskOut:
    account_map = account_map or {}
    strategy = {}
    if item.strategy_json:
        try:
            strategy = json.loads(item.strategy_json)
        except Exception:
            strategy = {}
    addition = {}
    raw_addition = getattr(item, "addition_json", None)
    if raw_addition:
        try:
            parsed = json.loads(raw_addition)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            addition = parsed
    return SyncTaskOut(
        id=item.id,
        uid=item.uid,
        name=item.name,
        enabled=item.enabled,
        source=_endpoint_out(item.source_type, item.source_path, getattr(item, "source_account_id", None), account_map),
        target=_endpoint_out(item.target_type, item.target_path, getattr(item, "target_account_id", None), account_map),
        mode=item.mode,
        strategy=strategy,
        drama_task_uids=list(drama_task_uids or []),
        addition=addition,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _execution_out(item: SyncExecution) -> SyncExecutionOut:
    stats: dict[str, Any] = {}
    if item.stats_json:
        try:
            parsed = json.loads(item.stats_json)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            stats = parsed
    return SyncExecutionOut(
        id=item.id,
        sync_task_id=item.sync_task_id,
        status=item.status,
        started_at=item.started_at,
        finished_at=item.finished_at,
        stage=item.stage,
        run_log=item.run_log,
        stats=stats,
        message=item.message,
        cancel_requested_at=getattr(item, "cancel_requested_at", None),
        cancel_requested_by=getattr(item, "cancel_requested_by", None),
        cancel_message=getattr(item, "cancel_message", None),
    )


@router.post(
    "/{sync_task_id:int}/executions/{sync_execution_id:int}/cancel",
    response_model=SyncExecutionOut,
    dependencies=[Depends(require_permissions(SYNC_RUN))],
)
def post_cancel_sync_execution(
    request: Request,
    sync_task_id: int,
    sync_execution_id: int,
    payload: SyncCancelIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    execution = (
        db.execute(select(SyncExecution).where(SyncExecution.id == sync_execution_id, SyncExecution.sync_task_id == sync_task_id))
        .scalars()
        .first()
    )
    if execution is None:
        raise ApiError(code="SYNC_EXECUTION_NOT_FOUND", message="同步执行不存在", http_status=404)
    if str(execution.status or "") != "running" or execution.finished_at is not None:
        raise ApiError(code="SYNC_EXECUTION_NOT_RUNNING", message="同步执行不在运行中", http_status=409)

    if execution.cancel_requested_at is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        execution.cancel_requested_at = now
        execution.cancel_requested_by = int(current.user.id)
        execution.cancel_message = str(payload.message) if payload and payload.message else None
        execution.stage = "aborting"
        execution.message = "cancel requested"
        execution.heartbeat_at = now

        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="sync_task.execution.cancel",
            target_type="sync_execution",
            target_id=str(sync_execution_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=execution.cancel_message,
        )
        db.commit()
        db.refresh(execution)
        refresh_running_sync_execution(db, execution, try_cancel=True)
        db.commit()
        db.refresh(execution)

    return _execution_out(execution)


@router.get("", response_model=list[SyncTaskOut], dependencies=[Depends(require_permissions(SYNC_READ))])
def get_sync_tasks(current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = list_sync_tasks(db)
    uids = [str(t.uid) for t in rows if getattr(t, "uid", None)]
    mapping: dict[str, list[str]] = {}
    if uids:
        links = (
            db.execute(
                select(SyncTaskDramaLink)
                .join(Task, SyncTaskDramaLink.task_uid == Task.task_uid)
                .where(SyncTaskDramaLink.sync_task_uid.in_(uids))
            )
            .scalars()
            .all()
        )
        for it in links:
            mapping.setdefault(str(it.sync_task_uid), []).append(str(it.task_uid))
    account_map = _build_account_map(db, rows)
    # Query running & latest executions for all tasks (for card progress bar & quick retry)
    task_ids = [int(t.id) for t in rows]
    running_map: dict[int, int] = {}
    latest_map: dict[int, dict[str, Any]] = {}
    if task_ids:
        recent_execs = (
            db.execute(
                select(SyncExecution)
                .where(SyncExecution.sync_task_id.in_(task_ids))
                .order_by(SyncExecution.started_at.desc(), SyncExecution.id.desc())
            )
            .scalars()
            .all()
        )
        for ex in recent_execs:
            tid = int(ex.sync_task_id)
            if ex.status == "running" and ex.finished_at is None and tid not in running_map:
                running_map[tid] = int(ex.id)
            if tid not in latest_map:
                st: dict[str, Any] = {}
                if ex.stats_json:
                    try:
                        parsed = json.loads(ex.stats_json)
                        if isinstance(parsed, dict):
                            st = parsed
                    except Exception as exc:
                        logger.debug("parse latest sync execution stats failed id=%s err=%s", ex.id, exc)
                latest_map[tid] = {
                    "id": int(ex.id),
                    "status": str(ex.status or ""),
                    "stage": ex.stage,
                    "started_at": ex.started_at.isoformat() if ex.started_at else None,
                    "finished_at": ex.finished_at.isoformat() if ex.finished_at else None,
                    "total_files": int(st.get("total_files", 0) or 0),
                    "done_files": int(st.get("done_files", 0) or 0),
                    "copied_files": int(st.get("copied_files", 0) or 0),
                    "deleted_files": int(st.get("deleted_files", 0) or 0),
                    "skipped_files": int(st.get("skipped_files", 0) or 0),
                    "failed_files": int(st.get("failed_files", 0) or 0),
                    "total_bytes": int(st.get("total_bytes", 0) or 0),
                    "done_bytes": int(st.get("done_bytes", 0) or 0),
                    "source_deleted_files": int(st.get("source_deleted_files", 0) or 0),
                    "message": ex.message,
                }
    result = []
    for t in rows:
        out = _task_out(t, drama_task_uids=mapping.get(str(t.uid), []), account_map=account_map)
        if int(t.id) in running_map:
            out.is_running = True
            out.running_execution_id = running_map[int(t.id)]
        if int(t.id) in latest_map:
            out.latest_execution = latest_map[int(t.id)]
        result.append(out)
    return result


@router.post("", response_model=SyncTaskOut, dependencies=[Depends(require_permissions(SYNC_WRITE))])
def post_sync_task(request: Request, payload: SyncTaskCreateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = create_sync_task(
        db,
        name=payload.name,
        enabled=payload.enabled,
        source=payload.source.model_dump(mode="json"),
        target=payload.target.model_dump(mode="json"),
        mode=payload.mode,
        strategy=payload.strategy.model_dump(mode="json"),
        drama_task_uids=list(payload.drama_task_uids or []),
        addition=payload.addition,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="sync_task.create",
        target_type="sync_task",
        target_id=str(task.id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(task)
    linked = (
        db.execute(
            select(SyncTaskDramaLink.task_uid)
            .join(Task, SyncTaskDramaLink.task_uid == Task.task_uid)
            .where(SyncTaskDramaLink.sync_task_uid == str(task.uid))
        )
        .scalars()
        .all()
    )
    return _task_out(task, drama_task_uids=[str(x) for x in linked if x], account_map=_build_account_map(db, [task]))


@router.patch("/{sync_task_id:int}", response_model=SyncTaskOut, dependencies=[Depends(require_permissions(SYNC_WRITE))])
def patch_sync_task(request: Request, sync_task_id: int, payload: SyncTaskUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = update_sync_task(db, sync_task_id, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="sync_task.update",
        target_type="sync_task",
        target_id=str(sync_task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(task)
    linked = (
        db.execute(
            select(SyncTaskDramaLink.task_uid)
            .join(Task, SyncTaskDramaLink.task_uid == Task.task_uid)
            .where(SyncTaskDramaLink.sync_task_uid == str(task.uid))
        )
        .scalars()
        .all()
    )
    return _task_out(task, drama_task_uids=[str(x) for x in linked if x], account_map=_build_account_map(db, [task]))


@router.delete("/{sync_task_id:int}", dependencies=[Depends(require_permissions(SYNC_WRITE))])
def delete_sync_task_by_id(request: Request, sync_task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    delete_sync_task(db, sync_task_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="sync_task.delete",
        target_type="sync_task",
        target_id=str(sync_task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return {"ok": True}


@router.get("/{sync_task_id:int}/executions", response_model=list[SyncExecutionOut], dependencies=[Depends(require_permissions(SYNC_READ))])
def get_sync_task_executions(sync_task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = list_sync_executions(db, sync_task_id)
    changed = False
    for item in rows:
        changed = refresh_running_sync_execution(db, item, try_cancel=True) or changed
    if changed:
        db.commit()
    return [_execution_out(e) for e in rows]


@router.get("/{sync_task_id:int}/executions/latest", response_model=SyncExecutionOut | None, dependencies=[Depends(require_permissions(SYNC_READ))])
def get_sync_task_execution_latest(
    sync_task_id: int,
    max_log_chars: int = 0,
    min_started_at: str | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    threshold = _parse_min_started_at(min_started_at)
    rows = list_sync_executions(db, sync_task_id, limit=20 if threshold else 1)
    if not rows:
        return None
    target = None
    for row in rows:
        row_started_at = getattr(row, "started_at", None)
        if threshold is not None:
            if row_started_at is None:
                continue
            normalized_started = row_started_at
            if normalized_started.tzinfo is None:
                normalized_started = normalized_started.replace(tzinfo=timezone.utc)
            if normalized_started < threshold:
                continue
        target = row
        break
    if target is None:
        return None
    changed = refresh_running_sync_execution(db, target, try_cancel=True)
    if changed:
        db.commit()
        db.refresh(target)
    out = _execution_out(target)
    if max_log_chars and out.run_log and len(out.run_log) > max_log_chars:
        out.run_log = out.run_log[-int(max_log_chars) :]
    return out


@router.get(
    "/{sync_task_id:int}/executions/{sync_execution_id:int}/files",
    response_model=SyncExecutionFilePageOut,
    dependencies=[Depends(require_permissions(SYNC_READ))],
)
def get_sync_execution_files(
    sync_task_id: int,
    sync_execution_id: int,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=1000),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    normalized_offset = max(0, int(offset))
    normalized_limit = max(1, min(int(limit), 1000))
    rows, total = list_sync_execution_files_page(
        db,
        sync_task_id,
        sync_execution_id,
        offset=normalized_offset,
        limit=normalized_limit,
    )
    return SyncExecutionFilePageOut(
        items=[
            SyncExecutionFileOut(
                id=r.id,
                sync_execution_id=r.sync_execution_id,
                path=r.path,
                action=r.action,
                status=r.status,
                size=r.size,
                message=r.message,
                updated_at=r.updated_at,
                created_at=r.created_at,
            )
            for r in rows
        ],
        total=total,
        offset=normalized_offset,
        limit=normalized_limit,
    )


@router.post("/local/browse", response_model=PathBrowseOut, dependencies=[Depends(require_permissions(SYNC_READ))])
def post_local_browse(payload: PathBrowseIn, current: CurrentUser = Depends(get_current_user)) -> PathBrowseOut:
    rel, exists, items, paths = browse_local_dir(payload.path)
    out_items = [
        PathBrowseItemOut(
            name=str(it["name"]),
            path=str(it["path"]),
            is_dir=bool(it.get("is_dir")),
            updated_at=it.get("updated_at"),
            size=it.get("size"),
        )
        for it in items[: int(payload.max_items)]
    ]
    out_paths = [PathBrowsePathOut(name=str(p["name"]), path=str(p["path"])) for p in paths]
    return PathBrowseOut(dir_path=str(rel), exists=bool(exists), paths=out_paths, items=out_items)


@router.post("/netdisk/browse", response_model=DriveBrowseOut, dependencies=[Depends(require_permissions(SYNC_READ))])
def post_netdisk_browse(payload: DriveBrowseIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> DriveBrowseOut:
    # v2.20 R2-137: 该接口仅用于浏览分享链接内容；无 shareurl 时直接返回 400 并指引使用 /api/drive-accounts/{id}/files?path=
    if not str(payload.shareurl or "").strip():
        raise ApiError(
            code="SYNC_BROWSE_REQUIRES_SHARE",
            message="该接口用于浏览分享链接内容；浏览网盘目录请用 GET /api/drive-accounts/{id}/files?path=",
            http_status=400,
        )
    account_name = str(payload.account_name or "").strip()
    if not account_name:
        raise ApiError(code="SYNC_NETDISK_ACCOUNT_INVALID", message="请先选择网盘账号", http_status=400)
    account = (
        db.execute(select(DriveAccount).where(DriveAccount.name == account_name)).scalars().first()
    )
    if account is None:
        raise ApiError(code="DRIVE_ACCOUNT_NOT_FOUND", message="指定账号不存在", http_status=404)
    # R2-31: 账号停用或 inactive 时明确报错并透传 last_error，不再静默回落到空目录
    if not bool(account.enabled):
        reason = str(getattr(account, "last_error", "") or "").strip()
        msg = f"账号「{account.name}」已停用或不可用：{reason}" if reason else f"账号「{account.name}」已停用，请先启用并探测"
        raise ApiError(code="DRIVE_ACCOUNT_INACTIVE", message=msg, http_status=400)
    if str(getattr(account, "runtime_status", "") or "").lower() == "inactive":
        reason = str(getattr(account, "last_error", "") or "").strip() or "账号状态异常，请先重新探测或重新授权"
        raise ApiError(code="DRIVE_ACCOUNT_INACTIVE", message=f"账号「{account.name}」不可用：{reason}", http_status=400)
    account = validate_netdisk_sync_account(db, int(account.id))
    base_path = get_netdisk_sync_base_path(account)
    # R2-26: 明确拒绝超出 base_path 的外部路径（不再静默回落成 /媒体库 内容）
    raw_dir = str(payload.dir_path or "").strip().replace("\\", "/")
    norm_base = "/" + str(base_path or "/").strip().replace("\\", "/").strip("/")
    if raw_dir and raw_dir != "/" and norm_base != "/":
        norm_req = "/" + raw_dir.strip("/")
        if norm_req != norm_base and not norm_req.startswith(norm_base + "/"):
            raise ApiError(
                code="SYNC_NETDISK_OUTSIDE_BASE",
                message=f"目录 {norm_req} 超出账号同步根目录 {norm_base}，请从根目录内浏览或改用网盘账号目录浏览接口",
                http_status=400,
            )
    scoped_payload = payload.model_copy(update={"dir_path": coerce_netdisk_path_to_base(payload.dir_path, base_path)})
    result = browse_drive_directory(db, scoped_payload)
    result.base_path = base_path
    result.dir_path = coerce_netdisk_path_to_base(result.dir_path, base_path)
    return result


@router.post("/{sync_task_id:int}/run", response_model=SyncExecutionOut, dependencies=[Depends(require_permissions(SYNC_RUN))])
@long_task(module="sync", action="run_sync_task", budget_s=300.0, task_name="手动执行网盘同步")
def post_run_sync_task(
    request: Request,
    sync_task_id: int,
    payload: SyncRunIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    override = payload.strategy.model_dump(mode="json") if payload and payload.strategy else None
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "sync run request sync_task_id=%s user_id=%s ip=%s override=%s",
            int(sync_task_id),
            int(getattr(current.user, "id", 0) or 0),
            get_client_ip(request),
            json.dumps(override, ensure_ascii=False) if override else None,
        )
    running = (
        db.execute(
            select(SyncExecution)
            .where(SyncExecution.sync_task_id == sync_task_id, SyncExecution.status == "running", SyncExecution.finished_at.is_(None))
            .order_by(SyncExecution.started_at.desc())
        )
        .scalars()
        .first()
    )
    if running is not None:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("sync run rejected sync_task_id=%s running_execution_id=%s", int(sync_task_id), int(running.id))
        raise ApiError(code="SYNC_TASK_RUNNING", message="同步任务正在执行", http_status=409, detail=str(running.id))
    task = get_sync_task(db, sync_task_id)
    db.close()
    execution = SyncExecutor(db).run_sync_task(
        task,
        strategy_override=override,
        audit_actor=current.user,
        audit_source=audit.SOURCE_MANUAL,
        audit_ip=get_client_ip(request),
    )
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "sync run finished sync_task_id=%s sync_execution_id=%s status=%s stage=%s",
            int(sync_task_id),
            int(getattr(execution, "id", 0) or 0),
            str(getattr(execution, "status", "") or ""),
            str(getattr(execution, "stage", "") or ""),
        )
    return _execution_out(execution)


@router.get("/{sync_task_id:int}/log/stream", dependencies=[Depends(require_permissions_scoped(SYNC_READ))])
def get_running_log_stream(
    request: Request,
    sync_task_id: int,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """SSE endpoint that tails the run_log of the currently running execution for a task."""
    _ = (request, current)
    return stream_sync_task_log(sync_task_id)


def _resolve_retry_failed_paths(db: Session, sync_task_id: int, retry_execution_id: int) -> list[str]:
    """v2.40.0: 从指定历史执行中提取所有失败文件路径，用于一键仅重试失败文件。"""
    exe = db.execute(
        select(SyncExecution).where(
            SyncExecution.id == int(retry_execution_id),
            SyncExecution.sync_task_id == int(sync_task_id),
        )
    ).scalars().first()
    if exe is None:
        raise ApiError(code="SYNC_EXECUTION_NOT_FOUND", message="未找到要重试的历史执行记录", http_status=404)
    rows = (
        db.execute(
            select(SyncExecutionFile.path).where(
                SyncExecutionFile.sync_execution_id == int(retry_execution_id),
                SyncExecutionFile.status == "failed",
            )
        )
        .scalars()
        .all()
    )
    paths = [str(p).strip() for p in rows if str(p or "").strip()]
    if not paths:
        raise ApiError(code="SYNC_NO_FAILED_FILES", message="该次执行没有失败的文件需要重试", http_status=400)
    return paths


@router.post("/{sync_task_id:int}/run/stream", dependencies=[Depends(require_permissions_scoped(SYNC_RUN))])
def post_run_sync_task_stream(
    request: Request,
    sync_task_id: int,
    payload: SyncRunIn | None = None,
    retry_execution_id: int | None = Query(default=None, ge=1),
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session = Depends(get_db),
):
    actor_user_id = int(getattr(current.user, "id", 0) or 0)
    actor_username = str(getattr(current.user, "username", "") or "") or None
    audit_ip = get_client_ip(request)
    override = payload.strategy.model_dump(mode="json") if payload and payload.strategy else None
    if retry_execution_id is not None:
        failed_paths = _resolve_retry_failed_paths(db, sync_task_id, retry_execution_id)
        override = dict(override or {})
        override["only_paths"] = failed_paths
    db.close()
    return stream_run_sync_task(
        sync_task_id,
        override=override,
        actor_user_id=actor_user_id,
        actor_username=actor_username,
        audit_ip=audit_ip,
        serialize_execution=_execution_out,
    )
