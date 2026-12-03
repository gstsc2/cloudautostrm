"""Batch B1: 统一后台异步作业引擎 BackgroundJobManager。

职责：
1. 有界全局线程池（默认 max_workers=8）+ 按 namespace 待调度队列（deque）与并发上限控制：
   排队作业不占全局工作线程，杜绝单一慢 namespace 打满全局线程池导致饥饿；
2. 原子 dedup_key 冲突处理：在同一把锁内支持 return_existing（幂等返回在途快照）或 raise（抛出自定义冲突异常）；
3. 统一取消令牌（cancel_event）：排队中立即标记 cancelled 且锁内复检防 cancel/start TOCTOU，运行中协作中止；
4. 与 task_heartbeat 联动：自动登记/刷新/注销活跃任务心跳，零数据库写锁开销；
5. 每个 namespace 以有界 OrderedDict 仅保留最近 N 条已完成记录，杜绝内存泄漏；
6. 优雅停机 shutdown(wait_seconds=10.0)：取消排队队列、广播取消在途作业并有界等待退出。
"""

from __future__ import annotations

from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_futures
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import threading
import time
from typing import Any, Callable, Literal
import uuid

from app.services import operation_logs, task_heartbeat

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = frozenset({"queued", "running"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _oplog_status_for_job(job_status: str) -> str:
    st = str(job_status or "").strip().lower()
    if st in {"failed", "timeout"}:
        return "failed"
    if st in {"cancelled", "stopped"}:
        return "stopped"
    return "success"


@dataclass
class _JobRecord:
    job_id: str
    namespace: str
    name: str
    status: str = "queued"
    finished: bool = False
    dedup_key: str | None = None
    stoppable: bool = True
    cancel_requested: bool = False
    stage: str = "queued"
    done: int = 0
    total: int = 0
    message: str = ""
    result: Any = None
    error: str | None = None
    created_at: str = field(default_factory=_utc_now_iso)
    started_at: str | None = None
    updated_at: str = field(default_factory=_utc_now_iso)
    finished_at: str | None = None
    duration_ms: int = 0
    extra: dict[str, Any] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    started_mono: float = field(default_factory=time.monotonic, repr=False)
    explicitly_finished: bool = False

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "job_id": self.job_id,
                "namespace": self.namespace,
                "name": self.name,
                "status": self.status,
                "finished": self.finished,
                "dedup_key": self.dedup_key,
                "stoppable": self.stoppable,
                "cancel_requested": self.cancel_requested,
                "stage": self.stage,
                "done": self.done,
                "total": self.total,
                "message": self.message,
                "result": self.result,
                "error": self.error,
                "created_at": self.created_at,
                "started_at": self.started_at,
                "updated_at": self.updated_at,
                "finished_at": self.finished_at,
                "duration_ms": self.duration_ms,
                "extra": self.extra,
            }
        )


@dataclass
class _PendingJob:
    record: _JobRecord
    fn: Callable[[JobContext], Any]
    timeout_seconds: float | None
    persist_oplog: bool


@dataclass
class JobContext:
    """透传给后台作业执行函数的上下文对象。"""

    job_id: str
    namespace: str
    cancel_event: threading.Event
    heartbeat: task_heartbeat.TaskHeartbeatHandle
    _update_cb: Callable[..., None] = field(repr=False)
    _finish_cb: Callable[..., None] = field(repr=False)

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def update(
        self,
        *,
        stage: str | None = None,
        done: int | None = None,
        total: int | None = None,
        message: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self._update_cb(
            stage=stage,
            done=done,
            total=total,
            message=message,
            extra=extra,
        )
        self.heartbeat.beat(
            stage,
            progress=message,
            done=done,
            total=total,
        )

    def finish(
        self,
        *,
        status: str = "completed",
        stage: str | None = "done",
        message: str | None = None,
        result: Any = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
        done: int | None = None,
        total: int | None = None,
        duration_ms: int | None = None,
    ) -> None:
        self._finish_cb(
            status=status,
            stage=stage,
            message=message,
            result=result,
            error=error,
            extra=extra,
            done=done,
            total=total,
            duration_ms=duration_ms,
        )


class BackgroundJobManager:
    """进程内统一后台异步作业管理器。"""

    def __init__(
        self,
        *,
        max_workers: int = 8,
        max_retained_per_namespace: int = 30,
    ) -> None:
        self._max_workers = max(1, int(max_workers))
        self._max_retained = max(1, int(max_retained_per_namespace))
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="bg-job",
        )
        self._namespaces: dict[str, OrderedDict[str, _JobRecord]] = {}
        self._pending_queues: dict[str, deque[_PendingJob]] = {}
        self._running_counts: dict[str, int] = {}
        self._concurrency_limits: dict[str, int] = {}
        self._active_futures: set[Future[Any]] = set()
        self._shutdown_flag = False

    def _ensure_namespace_locked(self, namespace: str, max_concurrency: int) -> OrderedDict[str, _JobRecord]:
        ns = str(namespace or "default").strip() or "default"
        store = self._namespaces.get(ns)
        if store is None:
            store = OrderedDict()
            self._namespaces[ns] = store
        if ns not in self._pending_queues:
            self._pending_queues[ns] = deque()
        if ns not in self._running_counts:
            self._running_counts[ns] = 0
        if ns not in self._concurrency_limits:
            self._concurrency_limits[ns] = max(1, int(max_concurrency or 1))
        return store

    def _prune_namespace_locked(self, namespace: str) -> None:
        store = self._namespaces.get(namespace)
        if store is None or len(store) <= self._max_retained:
            return
        finished_ids = [jid for jid, rec in store.items() if rec.finished]
        overflow = len(store) - self._max_retained
        for jid in finished_ids[: max(0, overflow)]:
            store.pop(jid, None)

    def _mark_cancelled_locked(self, record: _JobRecord, *, default_message: str) -> None:
        if record.finished:
            return
        now_iso = _utc_now_iso()
        record.status = "cancelled"
        record.finished = True
        record.stage = "cancelled"
        record.message = record.message or default_message
        record.updated_at = now_iso
        record.finished_at = now_iso
        record.duration_ms = max(0, int((time.monotonic() - record.started_mono) * 1000))
        self._prune_namespace_locked(record.namespace)

    def _update_record(
        self,
        record: _JobRecord,
        *,
        stage: str | None = None,
        done: int | None = None,
        total: int | None = None,
        message: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        now_iso = _utc_now_iso()
        with self._lock:
            if stage is not None:
                record.stage = str(stage)
            if done is not None:
                record.done = int(done)
            if total is not None:
                record.total = int(total)
            if message is not None:
                record.message = str(message)
            if extra:
                record.extra.update(copy.deepcopy(extra))
            record.updated_at = now_iso

    def _finish_record(
        self,
        record: _JobRecord,
        *,
        status: str = "completed",
        stage: str | None = "done",
        message: str | None = None,
        result: Any = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
        done: int | None = None,
        total: int | None = None,
        duration_ms: int | None = None,
    ) -> None:
        now_iso = _utc_now_iso()
        computed_dur = (
            max(0, int(duration_ms))
            if duration_ms is not None
            else max(0, int((time.monotonic() - record.started_mono) * 1000))
        )
        with self._lock:
            record.status = str(status)
            record.finished = True
            record.explicitly_finished = True
            if stage is not None:
                record.stage = str(stage)
            if done is not None:
                record.done = int(done)
            if total is not None:
                record.total = int(total)
            if message is not None:
                record.message = str(message)
            if result is not None:
                record.result = copy.deepcopy(result)
            if error is not None:
                record.error = str(error)
            if extra:
                record.extra.update(copy.deepcopy(extra))
            record.duration_ms = computed_dur
            record.updated_at = now_iso
            record.finished_at = now_iso
            self._prune_namespace_locked(record.namespace)

    def _run_pending_job(self, item: _PendingJob, *, slot_preacquired: bool) -> None:
        record = item.record
        ns = record.namespace
        try:
            with self._lock:
                # 锁内原子复检，彻底杜绝 cancel() 与启动间的 TOCTOU 竞态
                if record.finished or record.cancel_event.is_set() or self._shutdown_flag:
                    self._mark_cancelled_locked(record, default_message="作业在排队阶段已取消")
                    return
                record.status = "running"
                record.started_mono = time.monotonic()
                now_iso = _utc_now_iso()
                record.started_at = now_iso
                record.updated_at = now_iso
                if record.stage == "queued":
                    record.stage = "running"

            with task_heartbeat.start_task(
                f"{ns}:{record.job_id}",
                kind=ns,
                module=ns,
                action="run",
                name=record.name,
                stage=record.stage or "running",
                progress=record.message or record.name,
                stoppable=record.stoppable,
                stop_target=f"{ns}:{record.job_id}",
                timeout_seconds=item.timeout_seconds,
            ) as hb:
                ctx = JobContext(
                    job_id=record.job_id,
                    namespace=ns,
                    cancel_event=record.cancel_event,
                    heartbeat=hb,
                    _update_cb=lambda **kw: self._update_record(record, **kw),
                    _finish_cb=lambda **kw: self._finish_record(record, **kw),
                )
                try:
                    outcome = item.fn(ctx)
                    with self._lock:
                        already_finished = record.explicitly_finished
                    if not already_finished:
                        if record.cancel_event.is_set():
                            final_status = "cancelled"
                            outcome_err = None
                        elif isinstance(outcome, dict) and outcome.get("ok") is False:
                            final_status = "failed"
                            outcome_err = str(
                                outcome.get("error")
                                or outcome.get("message")
                                or "后台作业返回失败（ok=False）"
                            )[:500]
                        else:
                            final_status = "completed"
                            outcome_err = None
                        self._finish_record(
                            record,
                            status=final_status,
                            stage="done",
                            result=outcome,
                            error=outcome_err,
                        )
                except Exception as exc:
                    err_text = str(exc)[:500] or type(exc).__name__
                    logger.warning(
                        "background job failed namespace=%s job_id=%s name=%s err=%s",
                        ns,
                        record.job_id,
                        record.name,
                        exc,
                    )
                    with self._lock:
                        already_finished = record.explicitly_finished
                    if not already_finished:
                        self._finish_record(
                            record,
                            status="failed",
                            stage="aborted",
                            error=err_text,
                            message=f"执行失败：{err_text[:200]}",
                        )

            if item.persist_oplog:
                with self._lock:
                    snap = record.snapshot()
                try:
                    operation_logs.write_operation_log(
                        None,
                        module=ns,
                        action="background_job",
                        status=_oplog_status_for_job(str(snap["status"])),
                        trigger="background",
                        target_type=ns,
                        target_id=snap["job_id"],
                        target_name=snap["name"],
                        summary=str(snap.get("message") or snap["status"])[:500],
                        error_message=snap.get("error"),
                        duration_ms=int(snap.get("duration_ms") or 0),
                    )
                except Exception as log_exc:
                    logger.debug(
                        "background job oplog write failed namespace=%s job_id=%s err=%s",
                        ns,
                        record.job_id,
                        log_exc,
                    )
        finally:
            if slot_preacquired:
                self._release_slot_and_pump(ns)

    def _dispatch_locked(self, ns: str, item: _PendingJob) -> None:
        """在持锁前提下占一个 namespace 槽位并提交到全局线程池（绝不让排队任务占线程）。"""
        self._running_counts[ns] = self._running_counts.get(ns, 0) + 1
        try:
            fut = self._executor.submit(self._run_pending_job, item, slot_preacquired=True)
        except RuntimeError:
            self._running_counts[ns] = max(0, self._running_counts.get(ns, 1) - 1)
            self._mark_cancelled_locked(item.record, default_message="线程池已关闭，作业已取消")
            return
        self._active_futures.add(fut)

        def _cleanup_future(done_fut: Future[Any]) -> None:
            with self._lock:
                self._active_futures.discard(done_fut)

        fut.add_done_callback(_cleanup_future)

    def _release_slot_and_pump(self, ns: str) -> None:
        with self._lock:
            self._running_counts[ns] = max(0, self._running_counts.get(ns, 1) - 1)
            if self._shutdown_flag:
                return
            queue = self._pending_queues.get(ns)
            limit = self._concurrency_limits.get(ns, 1)
            while queue and self._running_counts.get(ns, 0) < limit:
                next_item = queue.popleft()
                if next_item.record.finished or next_item.record.cancel_event.is_set():
                    self._mark_cancelled_locked(next_item.record, default_message="作业在排队阶段已取消")
                    continue
                self._dispatch_locked(ns, next_item)

    def submit(
        self,
        namespace: str,
        fn: Callable[[JobContext], Any],
        *,
        name: str,
        dedup_key: str | None = None,
        on_duplicate: Literal["return_existing", "raise"] = "return_existing",
        duplicate_exc_factory: Callable[[dict[str, Any]], Exception] | None = None,
        max_concurrency: int = 2,
        timeout_seconds: float | None = None,
        initial_payload: dict[str, Any] | None = None,
        stoppable: bool = True,
        persist_oplog: bool = False,
        sync: bool = False,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        ns = str(namespace or "default").strip() or "default"
        clean_dedup = str(dedup_key).strip() if dedup_key is not None and str(dedup_key).strip() else None

        with self._lock:
            if self._shutdown_flag:
                raise RuntimeError("BackgroundJobManager 正在关闭，拒绝提交新作业")
            store = self._ensure_namespace_locked(ns, max_concurrency=max_concurrency)
            if clean_dedup is not None:
                for existing in store.values():
                    if existing.dedup_key == clean_dedup and not existing.finished and existing.status in _ACTIVE_STATUSES:
                        existing_snap = existing.snapshot()
                        if on_duplicate == "raise":
                            if duplicate_exc_factory is not None:
                                raise duplicate_exc_factory(existing_snap)
                            raise RuntimeError(f"重复作业正在运行：{ns}/{clean_dedup} (job #{existing.job_id})")
                        return existing_snap

            jid = str(job_id or "").strip() or uuid.uuid4().hex[:16]
            now_iso = _utc_now_iso()
            record = _JobRecord(
                job_id=jid,
                namespace=ns,
                name=str(name or f"{ns}:{jid}")[:160],
                status="queued",
                finished=False,
                dedup_key=clean_dedup,
                stoppable=bool(stoppable),
                stage="queued",
                created_at=now_iso,
                started_at=now_iso,
                updated_at=now_iso,
                extra=copy.deepcopy(initial_payload) if initial_payload else {},
            )
            store[jid] = record
            self._prune_namespace_locked(ns)
            initial_snap = record.snapshot()
            pending_item = _PendingJob(
                record=record,
                fn=fn,
                timeout_seconds=timeout_seconds,
                persist_oplog=bool(persist_oplog),
            )

            if not sync:
                limit = self._concurrency_limits.get(ns, max(1, int(max_concurrency or 1)))
                if self._running_counts.get(ns, 0) < limit:
                    self._dispatch_locked(ns, pending_item)
                else:
                    self._pending_queues[ns].append(pending_item)

        if sync:
            self._run_pending_job(pending_item, slot_preacquired=False)
            return self.get(ns, record.job_id) or initial_snap

        return initial_snap

    def get(self, namespace: str, job_id: str) -> dict[str, Any] | None:
        ns = str(namespace or "default").strip() or "default"
        clean_id = str(job_id or "").strip()
        with self._lock:
            store = self._namespaces.get(ns)
            if store is None:
                return None
            rec = store.get(clean_id)
            return rec.snapshot() if rec is not None else None

    def list_jobs(self, namespace: str, *, limit: int = 20) -> list[dict[str, Any]]:
        ns = str(namespace or "default").strip() or "default"
        cap = max(1, min(200, int(limit or 20)))
        with self._lock:
            store = self._namespaces.get(ns)
            if not store:
                return []
            items = list(store.values())[::-1][:cap]
            return [rec.snapshot() for rec in items]

    def cancel(self, namespace: str, job_id: str, *, message: str | None = None) -> dict[str, Any] | None:
        ns = str(namespace or "default").strip() or "default"
        clean_id = str(job_id or "").strip()
        with self._lock:
            store = self._namespaces.get(ns)
            if store is None:
                return None
            rec = store.get(clean_id)
            if rec is None:
                return None
            rec.cancel_event.set()
            if not rec.finished:
                now_iso = _utc_now_iso()
                rec.cancel_requested = True
                if message is not None:
                    rec.message = str(message)
                if rec.status == "queued":
                    self._mark_cancelled_locked(rec, default_message="作业在排队阶段已取消")
                else:
                    rec.updated_at = now_iso
            return rec.snapshot()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            ns_stats: dict[str, dict[str, int]] = {}
            queued_total = 0
            running_total = 0
            for ns, store in self._namespaces.items():
                q_cnt = sum(1 for r in store.values() if r.status == "queued" and not r.finished)
                r_cnt = sum(1 for r in store.values() if r.status == "running" and not r.finished)
                queued_total += q_cnt
                running_total += r_cnt
                ns_stats[ns] = {
                    "queued": q_cnt,
                    "running": r_cnt,
                    "retained": len(store),
                    "max_concurrency": self._concurrency_limits.get(ns, 0),
                }
            return {
                "max_workers": self._max_workers,
                "queued_total": queued_total,
                "running_total": running_total,
                "active_total": queued_total + running_total,
                "shutdown": self._shutdown_flag,
                "namespaces": ns_stats,
            }

    def shutdown(self, wait_seconds: float = 10.0) -> None:
        with self._lock:
            self._shutdown_flag = True
            for queue in self._pending_queues.values():
                while queue:
                    item = queue.popleft()
                    item.record.cancel_event.set()
                    self._mark_cancelled_locked(item.record, default_message="服务停机，排队作业已取消")
            for store in self._namespaces.values():
                for rec in store.values():
                    if not rec.finished:
                        rec.cancel_event.set()
                        if rec.status == "queued":
                            self._mark_cancelled_locked(rec, default_message="服务停机，排队作业已取消")
            pending = list(self._active_futures)
        if pending:
            wait_futures(pending, timeout=max(0.0, float(wait_seconds)))
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception as exc:
            logger.debug("background_job_manager executor shutdown warning: %s", exc)


background_job_manager = BackgroundJobManager(max_workers=8)
