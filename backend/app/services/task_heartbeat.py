"""R2-66 / R2-70 / R2-76 / F-076: 轻量内存长任务心跳、写锁持有者追踪与重任务串行槽位。

设计原则：
- 零数据库写入，避免观测自身加重 SQLite 写锁竞争；
- 供 `/api/system/overview` 暴露 `active_tasks` / `longest_unbeaten_task` / `db.writer_holder`；
- 供 `/api/operation-logs/running` 聚合实时运行态任务。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import threading
import time
from typing import Any, Iterator

logger = logging.getLogger(__name__)


@dataclass
class _ActiveTaskEntry:
    task_id: str
    kind: str
    name: str
    module: str = ""
    action: str = ""
    stage: str = ""
    progress: str | None = None
    progress_done: int | None = None
    progress_total: int | None = None
    stoppable: bool = False
    stop_target: str | None = None
    timeout_seconds: float | None = None
    started_mono: float = field(default_factory=time.monotonic)
    last_heartbeat_mono: float = field(default_factory=time.monotonic)
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


@dataclass
class _WriterHolderEntry:
    module: str
    action: str
    rid: str | None = None
    thread_id: int = field(default_factory=threading.get_ident)
    started_mono: float = field(default_factory=time.monotonic)
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


_LOCK = threading.Lock()
_ACTIVE: dict[str, _ActiveTaskEntry] = {}

# R2-70: 进程内重型后台任务（工作流 / 整理 / STRM 重建）串行可重入锁，避免整点堆叠互撞 SQLite 写锁
_HEAVY_WRITE_LOCK = threading.RLock()
_WRITER_LOCK = threading.Lock()
_WRITER_STACK: list[_WriterHolderEntry] = []


class TaskHeartbeatHandle:
    """长任务心跳上下文句柄：支持显式 beat() 与 with 语句自动注销。"""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id

    def beat(
        self,
        stage: str | None = None,
        *,
        progress: str | dict[str, Any] | None = None,
        done: int | None = None,
        total: int | None = None,
    ) -> None:
        now = time.monotonic()
        with _LOCK:
            entry = _ACTIVE.get(self.task_id)
            if entry is None:
                return
            entry.last_heartbeat_mono = now
            if stage is not None:
                entry.stage = str(stage)[:128]
            if isinstance(progress, dict):
                if progress.get("done") is not None:
                    entry.progress_done = int(progress["done"])
                if progress.get("total") is not None:
                    entry.progress_total = int(progress["total"])
                text = progress.get("text") or progress.get("label") or progress.get("message")
                if text is not None:
                    entry.progress = str(text)[:128]
            elif progress is not None:
                prog_str = str(progress)[:128]
                entry.progress = prog_str
                if done is None and total is None:
                    # 兼容历史 "done/total" 字符串进度写法（如 "15/120"），自动提取数值百分比
                    parts = prog_str.strip().split("/", 1)
                    if len(parts) == 2 and parts[0].strip().isdigit():
                        tot_head = parts[1].strip().split(" ", 1)[0]
                        if tot_head.isdigit() and int(tot_head) > 0:
                            entry.progress_done = int(parts[0].strip())
                            entry.progress_total = int(tot_head)
            if done is not None:
                entry.progress_done = int(done)
            if total is not None:
                entry.progress_total = int(total)

    def stop(self) -> None:
        with _LOCK:
            _ACTIVE.pop(self.task_id, None)

    def __enter__(self) -> "TaskHeartbeatHandle":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def start_task(
    task_id: str,
    *,
    kind: str,
    name: str,
    module: str | None = None,
    action: str | None = None,
    stage: str = "",
    progress: str | None = None,
    stoppable: bool = False,
    stop_target: str | None = None,
    timeout_seconds: float | None = None,
) -> TaskHeartbeatHandle:
    key = str(task_id)
    now = time.monotonic()
    with _LOCK:
        _ACTIVE[key] = _ActiveTaskEntry(
            task_id=key,
            kind=str(kind or "task")[:64],
            name=str(name or key)[:160],
            module=str(module or kind or "system")[:48],
            action=str(action or stage or "run")[:64],
            stage=str(stage or "")[:128],
            progress=str(progress)[:128] if progress else None,
            stoppable=bool(stoppable),
            stop_target=str(stop_target)[:128] if stop_target else None,
            timeout_seconds=float(timeout_seconds) if timeout_seconds is not None else None,
            started_mono=now,
            last_heartbeat_mono=now,
        )
    return TaskHeartbeatHandle(key)


@contextmanager
def track_db_writer(
    module: str,
    action: str = "write",
    *,
    rid: str | None = None,
) -> Iterator[None]:
    """R2-76: 登记当前正在写库的模块/动作/rid，供 overview.queue.db.writer_holder 与 503 日志溯源。"""
    entry = _WriterHolderEntry(
        module=str(module or "db")[:48],
        action=str(action or "write")[:64],
        rid=str(rid)[:64] if rid else None,
    )
    with _WRITER_LOCK:
        _WRITER_STACK.append(entry)
    try:
        yield
    finally:
        with _WRITER_LOCK:
            try:
                _WRITER_STACK.remove(entry)
            except ValueError as exc:
                logger.debug("track_db_writer remove skipped: %s", exc)


@contextmanager
def heavy_write_slot(
    module: str,
    action: str,
    *,
    name: str | None = None,
    rid: str | None = None,
    timeout_seconds: float | None = None,
) -> Iterator[None]:
    """R2-70 / R2-76: 进程内重任务串行槽位 + 写锁持有者登记（可重入，不阻塞嵌套调用）。"""
    _HEAVY_WRITE_LOCK.acquire()
    try:
        with track_db_writer(module, action, rid=rid):
            yield
    finally:
        _HEAVY_WRITE_LOCK.release()


def snapshot_writer_holder() -> dict[str, Any] | None:
    """R2-76: 返回当前最新持有写锁/重任务槽位的任务快照（无持锁者时返回 None）。"""
    now = time.monotonic()
    with _WRITER_LOCK:
        if not _WRITER_STACK:
            return None
        top = _WRITER_STACK[-1]
    return {
        "module": top.module,
        "action": top.action,
        "rid": top.rid,
        "started_at": top.started_at,
        "elapsed_seconds": round(max(0.0, now - top.started_mono), 1),
    }


def snapshot_active_tasks() -> dict[str, Any]:
    """返回当前活跃长任务列表与最久未心跳任务，供 /api/system/overview 与 /api/operation-logs/running 暴露。"""
    now = time.monotonic()
    items: list[dict[str, Any]] = []
    with _LOCK:
        entries = list(_ACTIVE.values())
    for e in entries:
        elapsed = max(0.0, now - e.started_mono)
        since_hb = max(0.0, now - e.last_heartbeat_mono)
        timed_out = bool(e.timeout_seconds is not None and elapsed > e.timeout_seconds)
        progress_obj = {
            "stage": e.stage,
            "done": int(e.progress_done) if e.progress_done is not None else 0,
            "total": int(e.progress_total) if e.progress_total is not None else 0,
            "message": str(e.progress or ""),
        }
        items.append(
            {
                "task_id": e.task_id,
                "kind": e.kind,
                "module": e.module,
                "action": e.action,
                "name": e.name,
                "stage": e.stage,
                "progress": progress_obj,
                "progress_text": e.progress,
                "progress_done": e.progress_done,
                "progress_total": e.progress_total,
                "progress_detail": {
                    "stage": e.stage,
                    "done": e.progress_done,
                    "total": e.progress_total,
                    "text": e.progress,
                    "message": e.progress or "",
                }
                if (e.progress_done is not None or e.progress_total is not None)
                else None,
                "stoppable": e.stoppable,
                "stop_target": e.stop_target,
                "started_at": e.started_at,
                "elapsed_seconds": round(elapsed, 1),
                "elapsed_ms": int(round(elapsed * 1000)),
                "seconds_since_heartbeat": round(since_hb, 1),
                "timeout_seconds": e.timeout_seconds,
                "timed_out": timed_out,
            }
        )
    items.sort(key=lambda x: (-float(x["seconds_since_heartbeat"]), -float(x["elapsed_seconds"])))
    return {
        "active_count": len(items),
        "tasks": items[:20],
        "longest_unbeaten_task": items[0] if items else None,
        "writer_holder": snapshot_writer_holder(),
    }


def clear_all_heartbeats() -> None:
    """仅供单测清理状态使用。"""
    with _LOCK:
        _ACTIVE.clear()
    with _WRITER_LOCK:
        _WRITER_STACK.clear()


from app.core.exception_handlers import register_writer_holder_provider as _register_writer_holder_provider  # noqa: E402

_register_writer_holder_provider(snapshot_writer_holder)
