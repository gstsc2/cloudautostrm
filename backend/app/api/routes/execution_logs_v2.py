"""执行日志拆表 v2、TMDB 搜索缓存与跨进程令牌锁运维 API（挂载在 `/api/infra`）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import not_found
from app.core.permissions import DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE, SYNC_READ, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.models.sync_execution import SyncExecution
from app.models.task_execution import TaskExecution
from app.services import drive_token_lock, execution_logs_v2, tmdb_search_cache

router = APIRouter()


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class TaskExecutionFileOut(_Out):
    id: int
    execution_id: int
    task_id: int
    origin_name: str
    target_name: str | None = None
    saved_fid: str | None = None
    relative_dir: str | None = None
    file_size: int
    status: str
    reason: str | None = None
    created_at: datetime


class LogEntryOut(_Out):
    id: int
    seq: int
    ts: datetime
    kind: str
    level: str
    stage: str | None = None
    message: str
    data_json: str | None = None


# ---------------------------------------------------------------- 执行日志拆表 v2


@router.get(
    "/task-executions/{execution_id:int}/logs",
    response_model=list[LogEntryOut],
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_task_execution_logs(
    execution_id: int,
    level: str | None = None,
    stage: str | None = None,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    auto_backfill: bool = True,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    exe = db.get(TaskExecution, execution_id)
    if exe is None:
        raise not_found("TASK_EXECUTION_NOT_FOUND", "任务执行记录不存在")
    if auto_backfill:
        created = execution_logs_v2.backfill_task_log_entries_from_run_log(db, exe)
        if created:
            db.commit()
    rows = execution_logs_v2.list_task_log_entries(db, execution_id, level=level, stage=stage, after_seq=after_seq, limit=limit)
    return [LogEntryOut.model_validate(r) for r in rows]


@router.get(
    "/task-executions/{execution_id:int}/files",
    response_model=list[TaskExecutionFileOut],
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_task_execution_files(
    execution_id: int,
    response: Response,
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    exe = db.get(TaskExecution, execution_id)
    if exe is None:
        raise not_found("TASK_EXECUTION_NOT_FOUND", "任务执行记录不存在")
    total = execution_logs_v2.count_task_execution_files(db, execution_id, status=status)
    rows = execution_logs_v2.list_task_execution_files(db, execution_id, status=status, limit=limit, offset=offset)
    response.headers["X-Total-Count"] = str(total)
    return [TaskExecutionFileOut.model_validate(r) for r in rows]


@router.get(
    "/sync-executions/{sync_execution_id:int}/logs",
    response_model=list[LogEntryOut],
    dependencies=[Depends(require_permissions(SYNC_READ))],
)
def get_sync_execution_logs(
    sync_execution_id: int,
    level: str | None = None,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    se = db.get(SyncExecution, sync_execution_id)
    if se is None:
        raise not_found("SYNC_EXECUTION_NOT_FOUND", "同步执行记录不存在")
    created = execution_logs_v2.persist_sync_execution_logs_v2(
        db, sync_execution_id=sync_execution_id, run_log=getattr(se, "run_log", None)
    )
    if created:
        db.commit()
    rows = execution_logs_v2.list_sync_log_entries(db, sync_execution_id, level=level, after_seq=after_seq, limit=limit)
    return [LogEntryOut.model_validate(r) for r in rows]


# ---------------------------------------------------------------- TMDB 搜索缓存


@router.get("/tmdb-search-cache/stats", dependencies=[Depends(require_permissions(TASK_READ))])
def get_tmdb_search_cache_stats(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    return tmdb_search_cache.get_search_cache_stats(db)


@router.post("/tmdb-search-cache/purge", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_purge_tmdb_search_cache(
    purge_all: bool = False,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    deleted = tmdb_search_cache.purge_expired_search_cache(db, purge_all=purge_all)
    db.commit()
    return {"ok": True, "deleted": deleted}


# ---------------------------------------------------------------- 跨进程网盘令牌锁


@router.get("/token-locks", dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_READ))])
def get_token_locks(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    return drive_token_lock.list_token_locks(db)


@router.delete("/token-locks/{account_id:int}", dependencies=[Depends(require_permissions(DRIVE_ACCOUNT_WRITE))])
def force_release_token_lock(
    account_id: int,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    released = drive_token_lock.release_token_lock(db, account_id=account_id)
    db.commit()
    return {"ok": True, "released": released}
