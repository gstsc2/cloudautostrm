"""执行日志拆表 v2 服务：结构化追剧文件明细、追剧日志条目与同步日志条目的写入、解析回填与查询。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.execution_logs_v2 import SyncExecutionLogEntry, TaskExecutionFile, TaskExecutionLogEntry
from app.models.task_execution import TaskExecution


def _now() -> datetime:
    return datetime.now(timezone.utc)


def append_task_log_entry(
    db: Session,
    *,
    execution_id: int,
    message: str,
    level: str = "INFO",
    kind: str = "log",
    stage: str | None = None,
    data: dict[str, Any] | None = None,
    seq: int | None = None,
) -> TaskExecutionLogEntry:
    if seq is None:
        current_max = db.execute(
            select(func.max(TaskExecutionLogEntry.seq)).where(TaskExecutionLogEntry.execution_id == int(execution_id))
        ).scalar()
        seq = int(current_max or 0) + 1
    row = TaskExecutionLogEntry(
        execution_id=int(execution_id),
        seq=int(seq),
        ts=_now(),
        kind=str(kind or "log")[:32],
        level=str(level or "INFO").upper()[:16],
        stage=str(stage)[:64] if stage else None,
        message=str(message or ""),
        data_json=json.dumps(data, ensure_ascii=False) if data else None,
    )
    db.add(row)
    db.flush()
    return row


def record_task_execution_file(
    db: Session,
    *,
    execution_id: int,
    task_id: int,
    origin_name: str,
    target_name: str | None = None,
    saved_fid: str | None = None,
    relative_dir: str | None = None,
    file_size: int = 0,
    status: str = "transferred",
    reason: str | None = None,
) -> TaskExecutionFile:
    row = TaskExecutionFile(
        execution_id=int(execution_id),
        task_id=int(task_id),
        origin_name=str(origin_name)[:512],
        target_name=str(target_name)[:512] if target_name else None,
        saved_fid=str(saved_fid)[:128] if saved_fid else None,
        relative_dir=str(relative_dir)[:1024] if relative_dir else None,
        file_size=int(file_size or 0),
        status=str(status or "transferred")[:32],
        reason=reason,
    )
    db.add(row)
    db.flush()
    return row


def backfill_task_log_entries_from_run_log(db: Session, execution: TaskExecution) -> int:
    """把老版 TaskExecution.run_log 纯文本按段拆解回填到 task_execution_log_entries。"""
    existing = db.execute(
        select(func.count()).where(TaskExecutionLogEntry.execution_id == execution.id)
    ).scalar()
    if existing:
        return 0
    raw = str(getattr(execution, "run_log", "") or "")
    if not raw.strip():
        return 0
    stage: str | None = None
    seq = 0
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("===============") and text.endswith("==============="):
            stage = text.strip("=").strip() or stage
            kind = "stage"
        else:
            kind = "log"
        level = "ERROR" if ("失败" in text or "异常" in text or "ERROR" in text) else (
            "WARNING" if ("警告" in text or "跳过" in text or "WARN" in text) else "INFO"
        )
        seq += 1
        db.add(
            TaskExecutionLogEntry(
                execution_id=execution.id,
                seq=seq,
                ts=_now(),
                kind=kind,
                level=level,
                stage=stage,
                message=text,
            )
        )
    db.flush()
    return seq


def list_task_log_entries(
    db: Session,
    execution_id: int,
    *,
    level: str | None = None,
    stage: str | None = None,
    after_seq: int = 0,
    limit: int = 200,
) -> list[TaskExecutionLogEntry]:
    stmt = select(TaskExecutionLogEntry).where(
        TaskExecutionLogEntry.execution_id == int(execution_id),
        TaskExecutionLogEntry.seq > int(after_seq or 0),
    )
    if level:
        stmt = stmt.where(TaskExecutionLogEntry.level == level.strip().upper())
    if stage:
        stmt = stmt.where(TaskExecutionLogEntry.stage == stage.strip())
    return list(
        db.scalars(stmt.order_by(TaskExecutionLogEntry.seq.asc(), TaskExecutionLogEntry.id.asc()).limit(max(1, min(limit, 1000)))).all()
    )


def count_task_execution_files(
    db: Session,
    execution_id: int,
    *,
    status: str | None = None,
) -> int:
    stmt = select(func.count()).select_from(TaskExecutionFile).where(TaskExecutionFile.execution_id == int(execution_id))
    if status:
        stmt = stmt.where(TaskExecutionFile.status == status.strip())
    return int(db.execute(stmt).scalar() or 0)


def list_task_execution_files(
    db: Session,
    execution_id: int,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[TaskExecutionFile]:
    stmt = select(TaskExecutionFile).where(TaskExecutionFile.execution_id == int(execution_id))
    if status:
        stmt = stmt.where(TaskExecutionFile.status == status.strip())
    safe_limit = max(1, min(int(limit or 50), 500))
    safe_offset = max(0, int(offset or 0))
    return list(
        db.scalars(stmt.order_by(TaskExecutionFile.id.asc()).offset(safe_offset).limit(safe_limit)).all()
    )


def append_sync_log_entry(
    db: Session,
    *,
    sync_execution_id: int,
    message: str,
    level: str = "INFO",
    kind: str = "log",
    stage: str | None = None,
    data: dict[str, Any] | None = None,
    seq: int | None = None,
) -> SyncExecutionLogEntry:
    if seq is None:
        current_max = db.execute(
            select(func.max(SyncExecutionLogEntry.seq)).where(
                SyncExecutionLogEntry.sync_execution_id == int(sync_execution_id)
            )
        ).scalar()
        seq = int(current_max or 0) + 1
    row = SyncExecutionLogEntry(
        sync_execution_id=int(sync_execution_id),
        seq=int(seq),
        ts=_now(),
        kind=str(kind or "log")[:32],
        level=str(level or "INFO").upper()[:16],
        stage=str(stage)[:64] if stage else None,
        message=str(message or ""),
        data_json=json.dumps(data, ensure_ascii=False) if data else None,
    )
    db.add(row)
    db.flush()
    return row


def persist_task_execution_v2(
    db: Session,
    *,
    execution: TaskExecution,
    transferred_entries: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """在 TaskExecution 落库时实时双写拆表 v2（结构化日志 + 文件明细），幂等安全。"""
    if not getattr(execution, "id", None):
        return {"log_entries": 0, "files": 0}
    log_count = backfill_task_log_entries_from_run_log(db, execution)
    file_count = 0
    if transferred_entries:
        existing_files = db.execute(
            select(func.count()).where(TaskExecutionFile.execution_id == int(execution.id))
        ).scalar()
        if not existing_files:
            for item in transferred_entries:
                if not isinstance(item, dict):
                    continue
                origin_name = str(item.get("origin_name") or item.get("target_name") or "").strip()
                if not origin_name:
                    continue
                record_task_execution_file(
                    db,
                    execution_id=int(execution.id),
                    task_id=int(execution.task_id),
                    origin_name=origin_name,
                    target_name=str(item.get("target_name") or "").strip() or None,
                    saved_fid=str(item.get("saved_fid") or "").strip() or None,
                    relative_dir=str(item.get("relative_dir") or "").strip() or None,
                    file_size=int(item.get("file_size") or item.get("size") or 0),
                    status=str(item.get("status") or "transferred").strip() or "transferred",
                    reason=str(item.get("reason") or "").strip() or None,
                )
                file_count += 1
    return {"log_entries": log_count, "files": file_count}


def persist_sync_execution_logs_v2(
    db: Session,
    *,
    sync_execution_id: int,
    run_log: str | None,
) -> int:
    """在 SyncExecution 结束时实时双写结构化同步日志条目（幂等）。"""
    eid = int(sync_execution_id or 0)
    if eid <= 0:
        return 0
    existing = db.execute(
        select(func.count()).where(SyncExecutionLogEntry.sync_execution_id == eid)
    ).scalar()
    if existing:
        return 0
    raw = str(run_log or "")
    if not raw.strip():
        return 0
    stage: str | None = None
    seq = 0
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("===============") and text.endswith("==============="):
            stage = text.strip("=").strip() or stage
            kind = "stage"
        else:
            kind = "log"
        level = "ERROR" if ("失败" in text or "异常" in text or "ERROR" in text) else (
            "WARNING" if ("警告" in text or "跳过" in text or "WARN" in text) else "INFO"
        )
        seq += 1
        db.add(
            SyncExecutionLogEntry(
                sync_execution_id=eid,
                seq=seq,
                ts=_now(),
                kind=kind,
                level=level,
                stage=stage,
                message=text,
            )
        )
    db.flush()
    return seq


def list_sync_log_entries(
    db: Session,
    sync_execution_id: int,
    *,
    level: str | None = None,
    after_seq: int = 0,
    limit: int = 200,
) -> list[SyncExecutionLogEntry]:
    from app.models.sync_execution import SyncExecution

    existing_cnt = db.execute(
        select(func.count()).where(SyncExecutionLogEntry.sync_execution_id == int(sync_execution_id))
    ).scalar()
    if not existing_cnt:
        se = db.get(SyncExecution, int(sync_execution_id))
        if se is not None and getattr(se, "run_log", None):
            persist_sync_execution_logs_v2(db, sync_execution_id=int(sync_execution_id), run_log=se.run_log)
    stmt = select(SyncExecutionLogEntry).where(
        SyncExecutionLogEntry.sync_execution_id == int(sync_execution_id),
        SyncExecutionLogEntry.seq > int(after_seq or 0),
    )
    if level:
        stmt = stmt.where(SyncExecutionLogEntry.level == level.strip().upper())
    return list(
        db.scalars(
            stmt.order_by(SyncExecutionLogEntry.seq.asc(), SyncExecutionLogEntry.id.asc()).limit(max(1, min(limit, 1000)))
        ).all()
    )
