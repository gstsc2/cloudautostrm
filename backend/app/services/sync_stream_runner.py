"""P1: 同步任务实时日志流与流式执行编排服务（从 api/routes/sync_tasks.py 下沉）。

职责：
1. 承接 `GET /api/sync-tasks/{id}/log/stream` 与 `POST /api/sync-tasks/{id}/run/stream`；
2. 内部短事务统一走 `session_scope(bind=bind, auto_commit=False)`，消除路由层裸 SessionLocal() 与裸 threading.Thread。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import queue
import threading
import time
from typing import Any, Callable

from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.core.errors import ApiError
from app.db.session import session_scope
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.sync_executor import SyncExecutor
from app.models.sync_execution import SyncExecution
from app.services import audit
from app.services.sync_tasks import get_sync_task

logger = logging.getLogger(__name__)


def _sse_bytes(event: str, data: object) -> bytes:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


def _parse_stats(exe: Any) -> dict[str, Any]:
    raw = getattr(exe, "stats_json", None)
    if not raw:
        return {}
    try:
        s = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError) as exc:
        logger.debug("parse sync execution stats_json failed: %s", exc)
        return {}
    if not isinstance(s, dict):
        return {}
    return {
        "total_files": s.get("total_files", 0),
        "done_files": s.get("done_files", 0),
        "success_files": s.get("success_files", s.get("copied_files", 0)),
        "skipped_files": s.get("skipped_files", 0),
        "failed_files": s.get("failed_files", 0),
    }


def _stats_log_version(exe: Any) -> int | None:
    raw = getattr(exe, "stats_json", None)
    if not raw:
        return None
    try:
        s = json.loads(raw) if isinstance(raw, str) else raw
        value = s.get("log_version") if isinstance(s, dict) else None
    except (json.JSONDecodeError, TypeError, AttributeError) as exc:
        logger.debug("parse sync execution log_version failed: %s", exc)
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError) as exc:
        logger.debug("coerce sync execution log_version=%r failed: %s", value, exc)
        return None


def stream_sync_task_log(
    sync_task_id: int,
    *,
    bind: Any = None,
) -> StreamingResponse:
    """SSE endpoint backing service: tail run_log of the latest/running execution for a sync task."""
    with session_scope(bind=bind, auto_commit=False) as db:
        running = (
            db.execute(
                select(SyncExecution)
                .where(
                    SyncExecution.sync_task_id == sync_task_id,
                    SyncExecution.status == "running",
                    SyncExecution.finished_at.is_(None),
                )
                .order_by(SyncExecution.started_at.desc())
            )
            .scalars()
            .first()
        )
        if running is None:
            running = (
                db.execute(
                    select(SyncExecution)
                    .where(SyncExecution.sync_task_id == sync_task_id)
                    .order_by(SyncExecution.started_at.desc())
                )
                .scalars()
                .first()
            )
        if running is None:
            raise ApiError(code="SYNC_EXECUTION_NOT_FOUND", message="该任务没有执行记录", http_status=404)
        execution_id = int(running.id)
        is_already_finished = running.finished_at is not None or running.status != "running"

    def gen():
        yield _sse_bytes(
            "init",
            {
                "sync_task_id": sync_task_id,
                "execution_id": execution_id,
                "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            },
        )

        if is_already_finished:
            with session_scope(bind=bind, auto_commit=False) as db:
                exe = db.execute(select(SyncExecution).where(SyncExecution.id == execution_id)).scalars().first()
                if exe is None:
                    yield _sse_bytes("done", {"status": "failed", "message": "执行记录不存在"})
                    return
                current_log = str(exe.run_log or "")
                current_status = str(exe.status or "")
                message = str(exe.message or "")
                progress = _parse_stats(exe)
            for line in current_log.splitlines():
                if line:
                    yield _sse_bytes("log", {"line": line})
            if progress:
                yield _sse_bytes("progress", progress)
            yield _sse_bytes("done", {"status": current_status, "message": message})
            return

        last_log_len = 0
        last_log_version: int | None = None
        while True:
            time.sleep(2)
            with session_scope(bind=bind, auto_commit=False) as db:
                exe = db.execute(select(SyncExecution).where(SyncExecution.id == execution_id)).scalars().first()
                if exe is None:
                    yield _sse_bytes("done", {"status": "failed", "message": "执行记录不存在"})
                    break
                current_log = str(exe.run_log or "")
                current_status = str(exe.status or "")
                current_stage = str(exe.stage or "")
                finished = exe.finished_at is not None
                message = str(exe.message or "")
                progress = _parse_stats(exe)
                log_version = _stats_log_version(exe)
            if log_version is not None:
                current_lines = current_log.splitlines()
                if last_log_version is None:
                    new_lines = current_lines
                else:
                    delta = max(0, int(log_version) - int(last_log_version))
                    new_lines = current_lines[-delta:] if delta else []
                for line in new_lines:
                    if line:
                        yield _sse_bytes("log", {"line": line})
                last_log_version = int(log_version)
            elif len(current_log) > last_log_len:
                new_text = current_log[last_log_len:]
                for line in new_text.splitlines():
                    if line:
                        yield _sse_bytes("log", {"line": line})
                last_log_len = len(current_log)
            if progress:
                yield _sse_bytes("progress", progress)
            if current_stage:
                yield _sse_bytes("stage", {"stage": current_stage})
            if finished or current_status != "running":
                yield _sse_bytes("done", {"status": current_status, "message": message})
                break
            yield b": ping\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def stream_run_sync_task(
    sync_task_id: int,
    *,
    override: dict[str, Any] | None,
    actor_user_id: int,
    actor_username: str | None,
    audit_ip: str | None,
    serialize_execution: Callable[[SyncExecution], Any],
    bind: Any = None,
) -> StreamingResponse:
    """SSE endpoint backing service: run a sync task in background thread and stream logs/progress."""
    init_payload = {
        "sync_task_id": int(sync_task_id),
        "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    with session_scope(bind=bind, auto_commit=False) as adb:
        running = (
            adb.execute(
                select(SyncExecution)
                .where(
                    SyncExecution.sync_task_id == sync_task_id,
                    SyncExecution.status == "running",
                    SyncExecution.finished_at.is_(None),
                )
                .order_by(SyncExecution.started_at.desc())
            )
            .scalars()
            .first()
        )
        if running is not None:
            raise ApiError(code="SYNC_TASK_RUNNING", message="同步任务正在执行", http_status=409, detail=str(running.id))

    q: queue.Queue[tuple[str, object]] = queue.Queue()
    done_sentinel = object()

    def emit_line(line: str) -> None:
        q.put(("log", line))

    def emit_stage(stage: str) -> None:
        q.put(("stage", stage))

    def emit_progress(payload: dict) -> None:
        q.put(("progress", dict(payload or {})))

    def worker() -> None:
        log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage, emit_progress=emit_progress)
        try:
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "sync run(stream) start sync_task_id=%s user_id=%s ip=%s override=%s",
                    int(sync_task_id),
                    actor_user_id,
                    audit_ip,
                    json.dumps(override, ensure_ascii=False) if override else None,
                )
            with session_scope(bind=bind, auto_commit=False) as wdb:
                wtask = get_sync_task(wdb, sync_task_id)
            execution = SyncExecutor(db=None).run_sync_task(
                wtask,
                log=log,
                strategy_override=override,
                audit_actor=audit.user_actor(actor_user_id, actor_username),
                audit_source=audit.SOURCE_MANUAL,
                audit_ip=audit_ip,
            )
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "sync run(stream) finished sync_task_id=%s sync_execution_id=%s status=%s stage=%s",
                    int(sync_task_id),
                    int(getattr(execution, "id", 0) or 0),
                    str(getattr(execution, "status", "") or ""),
                    str(getattr(execution, "stage", "") or ""),
                )
            q.put(
                (
                    "done",
                    {
                        "status": execution.status,
                        "message": execution.message,
                        "execution": serialize_execution(execution).model_dump(mode="json"),
                    },
                )
            )
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "sync run(stream) failed sync_task_id=%s err=%s",
                    int(sync_task_id),
                    message,
                )
            q.put(
                (
                    "done",
                    {
                        "status": "failed",
                        "message": message,
                        "execution": {
                            "id": 0,
                            "sync_task_id": sync_task_id,
                            "status": "failed",
                            "started_at": log.started_at.isoformat(),
                            "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "stage": log.stage,
                            "run_log": log.render(),
                            "stats": {},
                            "message": message,
                        },
                    },
                )
            )
        finally:
            q.put(("done_sentinel", done_sentinel))

    threading.Thread(target=worker, daemon=True).start()

    def gen():
        yield _sse_bytes("init", init_payload)
        while True:
            try:
                kind, value = q.get(timeout=15)
            except queue.Empty:
                yield b": ping\n\n"
                continue
            if kind == "log":
                yield _sse_bytes("log", {"line": str(value)})
                continue
            if kind == "stage":
                yield _sse_bytes("stage", {"stage": str(value)})
                continue
            if kind == "progress":
                yield _sse_bytes("progress", value)
                continue
            if kind == "done":
                yield _sse_bytes("done", value)
                continue
            if kind == "done_sentinel":
                break

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
