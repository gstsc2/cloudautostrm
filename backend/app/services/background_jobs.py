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
_WORKER_TLS = threading.local()

_DEFAULT_NAMESPACE_META: dict[str, tuple[str, str]] = {
    "workflow_run": ("normal", "可视化工作流执行"),
    "post_ingest": ("high", "入库后自动收尾"),
    "tg_share_capture": ("high", "Telegram 分享转存"),
    "baidu_qr_unicast": ("high", "百度网盘扫码登录"),
    "tg_bot_updates": ("high", "Telegram 机器人消息"),
    "drive_signin": ("normal", "网盘自动签到"),
    "sync_trigger": ("normal", "联动同步触发"),
    "library_repair": ("normal", "库内重整"),
    "library_migrate": ("normal", "入库搬迁"),
    "strm_sync": ("normal", "STRM 同步"),
    "music_strm": ("normal", "同步音乐库播放文件"),
    "strm_preview_bg": ("low", "STRM 预览差异"),
    "native_cas": ("low", "云盘秒传指纹登记"),
    "sidecar_mirror": ("low", "字幕海报同步"),
    "media_refresh": ("normal", "媒体库刷新"),
    "emby_trailing_scan": ("low", "媒体库延迟补刷"),
    "nfo_backfill": ("low", "影片资料文件补全"),
    "tmdb_refresh": ("normal", "TMDB 影视资料刷新"),
    "three_way_reconcile": ("low", "三方对账扫描"),
    "strm_prefix_audit": ("low", "STRM 路径核对"),
    "strm_platform_migrate": ("low", "跨平台 STRM 与元数据迁移"),
    "strm_platform_preview": ("normal", "跨平台迁移目录对齐与预演"),
    "monitor_renumber": ("normal", "综艺重编号"),
    "variety_renumber": ("normal", "综艺重编号"),
    "manual_organize": ("normal", "手动整理"),
    "selfcheck": ("normal", "系统体检"),
    "lsdir_scan": ("low", "网盘目录缓存扫盘"),
    "lsdir_batch_refresh": ("low", "批量目录缓存刷新"),
    "drive_lsdir_clear": ("normal", "清理网盘目录缓存"),
    "notify_dispatch": ("low", "消息通知发送"),
    "startup_sequencer": ("low", "开机延迟启动任务"),
    "drama_slot_backfill": ("low", "追剧分集进度核验"),
    "bluray_migrate": ("low", "蓝光原盘目录迁移"),
    "dl2_prewarm": ("low", "下集直链预热"),
    "drama_auto_search": ("normal", "追剧自动搜源"),
    "drama_search_dispatch": ("normal", "追剧自动搜片"),
    "drama_stream": ("normal", "追剧转存执行"),
    "drama_linked": ("normal", "追剧联动同步"),
    "drama_initial_run": ("normal", "追剧首次执行"),
    "drive_probe": ("low", "网盘账号探活"),
    "drive_init_dirs": ("low", "网盘初始目录检查"),
    "pan123_ephemeral_gc": ("low", "123网盘临时分享清理"),
    "library_dedup": ("low", "媒体库去重清理"),
    "library_health": ("low", "媒体库健康巡检"),
    "mediainfo_sync_job": ("low", "视频画质音轨同步"),
    "mediainfo_preprobe": ("low", "视频画质音轨预读"),
    "playback_replica_jit": ("high", "子号点播即时缓存"),
    "replica_jobs": ("low", "子号播放缓存备份"),
    "playback_replica_lru": ("low", "子号过期缓存自动清理"),
    "playback_replica_mirror": ("low", "115 批量低频备份"),
    "playback_replica_share_gc": ("low", "临时分享过期回收"),
}


def is_in_worker_pool(pool_kind: str | None = None) -> bool:
    """判断当前线程是否正处于 BackgroundJobManager 工作池内部。"""
    cur = getattr(_WORKER_TLS, "pool_kind", None)
    if pool_kind is None:
        return cur in {"main", "ephemeral"}
    return cur == pool_kind


def assert_no_nested_wait(target_pool: Literal["main", "ephemeral"] = "main") -> None:
    """防嵌套池死锁护栏：禁止同池工作线程同步阻塞等待同池新提交任务。"""
    if getattr(_WORKER_TLS, "pool_kind", None) == target_pool:
        raise RuntimeError("Nested BackgroundJobManager wait detected; would deadlock")


def _set_worker_pool_kind(pool_kind: str | None) -> tuple[bool, str | None]:
    had = hasattr(_WORKER_TLS, "pool_kind")
    prev = getattr(_WORKER_TLS, "pool_kind", None)
    if pool_kind is None:
        if had:
            delattr(_WORKER_TLS, "pool_kind")
    else:
        _WORKER_TLS.pool_kind = pool_kind
    return had, prev


def _restore_worker_pool_kind(had: bool, prev: str | None) -> None:
    if had:
        _WORKER_TLS.pool_kind = prev
    elif hasattr(_WORKER_TLS, "pool_kind"):
        delattr(_WORKER_TLS, "pool_kind")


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
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    on_cancel: Callable[[], None] | None = field(default=None, repr=False)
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
        ephemeral_max_workers: int = 4,
    ) -> None:
        self._max_workers = max(1, int(max_workers))
        self._max_retained = max(1, int(max_retained_per_namespace))
        self._ephemeral_max_workers = max(1, int(ephemeral_max_workers))
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="bg-job",
        )
        self._ephemeral_executor = ThreadPoolExecutor(
            max_workers=self._ephemeral_max_workers,
            thread_name_prefix="bg-ephemeral",
        )
        self._namespaces: dict[str, OrderedDict[str, _JobRecord]] = {}
        self._namespace_meta: dict[str, dict[str, Any]] = {}
        self._pending_queues: dict[str, deque[_PendingJob]] = {}
        self._running_counts: dict[str, int] = {}
        self._concurrency_limits: dict[str, int] = {}
        self._active_futures: set[Future[Any]] = set()
        self._ephemeral_futures: set[Future[Any]] = set()
        self._ephemeral_running = 0
        self._ephemeral_submitted_total = 0
        self._shutdown_flag = False
        self._shutdown_event = threading.Event()

    def is_shutting_down(self) -> bool:
        return bool(self._shutdown_flag or self._shutdown_event.is_set())

    def wait_shutdown(self, timeout: float) -> bool:
        return bool(self._shutdown_event.wait(max(0.0, float(timeout))))

    def _ensure_namespace_locked(
        self,
        namespace: str,
        max_concurrency: int,
        *,
        priority: str | None = None,
        namespace_label: str | None = None,
    ) -> OrderedDict[str, _JobRecord]:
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
        default_prio, default_label = _DEFAULT_NAMESPACE_META.get(ns, ("normal", ns))
        meta = self._namespace_meta.get(ns)
        if meta is None:
            meta = {"priority": default_prio, "label": default_label}
            self._namespace_meta[ns] = meta
        if priority is not None and str(priority).strip().lower() in {"high", "normal", "low"}:
            meta["priority"] = str(priority).strip().lower()
        if namespace_label is not None and str(namespace_label).strip():
            meta["label"] = str(namespace_label).strip()
        return store

    def register_namespace_meta(self, namespace: str, *, label: str = "", priority: str | None = None) -> None:
        ns = str(namespace or "").strip()
        if not ns:
            return
        with self._lock:
            default_prio, default_label = _DEFAULT_NAMESPACE_META.get(ns, ("normal", ns))
            meta = self._namespace_meta.get(ns)
            if meta is None:
                meta = {"priority": default_prio, "label": default_label}
                self._namespace_meta[ns] = meta
            if priority is not None and str(priority).strip().lower() in {"high", "normal", "low"}:
                meta["priority"] = str(priority).strip().lower()
            if str(label or "").strip():
                meta["label"] = str(label).strip()

    def _prune_namespace_locked(self, namespace: str) -> None:
        store = self._namespaces.get(namespace)
        if store is None or len(store) <= self._max_retained:
            return
        finished_ids = [jid for jid, rec in store.items() if rec.finished]
        overflow = len(store) - self._max_retained
        for jid in finished_ids[: max(0, overflow)]:
            store.pop(jid, None)

    def _mark_cancelled_locked(self, record: _JobRecord, *, default_message: str) -> Callable[[], None] | None:
        if record.finished:
            return None
        now_iso = _utc_now_iso()
        record.status = "cancelled"
        record.finished = True
        record.stage = "cancelled"
        record.message = record.message or default_message
        record.updated_at = now_iso
        record.finished_at = now_iso
        record.duration_ms = max(0, int((time.monotonic() - record.started_mono) * 1000))
        cb = record.on_cancel
        record.on_cancel = None
        record.done_event.set()
        self._prune_namespace_locked(record.namespace)
        return cb

    @staticmethod
    def _invoke_cancel_callbacks(callbacks: list[Callable[[], None]]) -> None:
        for cb in callbacks:
            try:
                cb()
            except Exception as exc:
                logger.warning("background job on_cancel callback failed: %s", exc)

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
            record.done_event.set()
            self._prune_namespace_locked(record.namespace)

    def _run_pending_job(self, item: _PendingJob, *, slot_preacquired: bool) -> None:
        record = item.record
        ns = record.namespace
        tls_state: tuple[bool, str | None] | None = None
        if slot_preacquired:
            tls_state = _set_worker_pool_kind("main")
        try:
            cancel_cb: Callable[[], None] | None = None
            with self._lock:
                # 锁内原子复检，彻底杜绝 cancel() 与启动间的 TOCTOU 竞态
                if record.finished or record.cancel_event.is_set() or self._shutdown_flag:
                    cancel_cb = self._mark_cancelled_locked(record, default_message="作业在排队阶段已取消")
                else:
                    record.status = "running"
                    record.on_cancel = None
                    record.started_mono = time.monotonic()
                    now_iso = _utc_now_iso()
                    record.started_at = now_iso
                    record.updated_at = now_iso
                    if record.stage == "queued":
                        record.stage = "running"
            if cancel_cb is not None:
                self._invoke_cancel_callbacks([cancel_cb])
                return
            if record.finished:
                return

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
            if tls_state is not None:
                _restore_worker_pool_kind(*tls_state)
            if slot_preacquired:
                self._release_slot_and_pump(ns)

    def _dispatch_locked(self, ns: str, item: _PendingJob) -> Callable[[], None] | None:
        """在持锁前提下占一个 namespace 槽位并提交到全局线程池（绝不让排队任务占线程）。"""
        self._running_counts[ns] = self._running_counts.get(ns, 0) + 1
        try:
            fut = self._executor.submit(self._run_pending_job, item, slot_preacquired=True)
        except RuntimeError:
            self._running_counts[ns] = max(0, self._running_counts.get(ns, 1) - 1)
            return self._mark_cancelled_locked(item.record, default_message="线程池已关闭，作业已取消")
        self._active_futures.add(fut)

        def _cleanup_future(done_fut: Future[Any]) -> None:
            with self._lock:
                self._active_futures.discard(done_fut)

        fut.add_done_callback(_cleanup_future)
        return None

    def _release_slot_and_pump(self, ns: str) -> None:
        cancel_cbs: list[Callable[[], None]] = []
        with self._lock:
            self._running_counts[ns] = max(0, self._running_counts.get(ns, 1) - 1)
            if self._shutdown_flag:
                return
            queue = self._pending_queues.get(ns)
            limit = self._concurrency_limits.get(ns, 1)
            while queue and self._running_counts.get(ns, 0) < limit:
                next_item = queue.popleft()
                if next_item.record.finished or next_item.record.cancel_event.is_set():
                    cb = self._mark_cancelled_locked(next_item.record, default_message="作业在排队阶段已取消")
                    if cb is not None:
                        cancel_cbs.append(cb)
                    continue
                cb = self._dispatch_locked(ns, next_item)
                if cb is not None:
                    cancel_cbs.append(cb)
        if cancel_cbs:
            self._invoke_cancel_callbacks(cancel_cbs)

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
        priority: str | None = None,
        namespace_label: str | None = None,
        cancel_event: threading.Event | None = None,
        on_cancel: Callable[[], None] | None = None,
        wait_timeout: float | None = None,
        max_pending: int | None = None,
    ) -> dict[str, Any]:
        ns = str(namespace or "default").strip() or "default"
        clean_dedup = str(dedup_key).strip() if dedup_key is not None and str(dedup_key).strip() else None
        if wait_timeout is not None and not sync:
            assert_no_nested_wait("main")

        dispatch_cancel_cb: Callable[[], None] | None = None
        with self._lock:
            if self._shutdown_flag:
                raise RuntimeError("BackgroundJobManager 正在关闭，拒绝提交新作业")
            store = self._ensure_namespace_locked(
                ns,
                max_concurrency=max_concurrency,
                priority=priority,
                namespace_label=namespace_label,
            )
            if clean_dedup is not None:
                for existing in store.values():
                    if existing.dedup_key == clean_dedup and not existing.finished and existing.status in _ACTIVE_STATUSES:
                        existing_snap = existing.snapshot()
                        if on_duplicate == "raise":
                            if duplicate_exc_factory is not None:
                                raise duplicate_exc_factory(existing_snap)
                            raise RuntimeError(f"重复作业正在运行：{ns}/{clean_dedup} (job #{existing.job_id})")
                        return existing_snap

            limit = self._concurrency_limits.get(ns, max(1, int(max_concurrency or 1)))
            if (
                not sync
                and max_pending is not None
                and int(max_pending) >= 0
                and self._running_counts.get(ns, 0) >= limit
                and len(self._pending_queues[ns]) >= int(max_pending)
            ):
                return {
                    "job_id": "",
                    "namespace": ns,
                    "name": str(name or ns)[:160],
                    "status": "dropped",
                    "dropped": True,
                    "finished": True,
                    "queued": len(self._pending_queues[ns]),
                }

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
                cancel_event=cancel_event if cancel_event is not None else threading.Event(),
                on_cancel=on_cancel,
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
                if self._running_counts.get(ns, 0) < limit:
                    dispatch_cancel_cb = self._dispatch_locked(ns, pending_item)
                else:
                    self._pending_queues[ns].append(pending_item)

        if dispatch_cancel_cb is not None:
            self._invoke_cancel_callbacks([dispatch_cancel_cb])
            return self.get(ns, record.job_id) or initial_snap

        if sync:
            self._run_pending_job(pending_item, slot_preacquired=False)
            return self.get(ns, record.job_id) or initial_snap

        if wait_timeout is not None:
            return self.wait_for_job(ns, record.job_id, timeout=float(wait_timeout)) or initial_snap

        return initial_snap

    def wait_for_job(
        self,
        namespace: str,
        job_id: str,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """阻塞等待指定作业完成（禁止在 main 工作池内部调用，防止同池嵌套死锁）。"""
        assert_no_nested_wait("main")
        ns = str(namespace or "default").strip() or "default"
        clean_id = str(job_id or "").strip()
        with self._lock:
            store = self._namespaces.get(ns)
            rec = store.get(clean_id) if store is not None else None
            if rec is None:
                return None
            if rec.finished:
                return rec.snapshot()
            done_ev = rec.done_event
        done_ev.wait(timeout=timeout)
        return self.get(ns, clean_id)

    def submit_ephemeral(
        self,
        fn: Callable[[], Any],
        *,
        name: str = "ephemeral",
        ignore_errors: bool = True,
    ) -> Future[Any] | None:
        """投递轻量级一次性后台任务至有界 ephemeral 线程池（默认 4 线程，统一纳管与优雅停机）。"""
        job_label = str(name or "ephemeral").strip() or "ephemeral"

        def _ephemeral_runner() -> Any:
            with self._lock:
                self._ephemeral_running += 1
            tls_state = _set_worker_pool_kind("ephemeral")
            try:
                return fn()
            except Exception as exc:
                if ignore_errors:
                    logger.warning("ephemeral background job failed name=%s err=%s", job_label, exc)
                    return None
                raise
            finally:
                _restore_worker_pool_kind(*tls_state)
                with self._lock:
                    self._ephemeral_running = max(0, self._ephemeral_running - 1)

        with self._lock:
            if self._shutdown_flag:
                logger.debug("submit_ephemeral skipped during shutdown name=%s", job_label)
                return None
            self._ephemeral_submitted_total += 1
            try:
                fut = self._ephemeral_executor.submit(_ephemeral_runner)
            except RuntimeError as exc:
                logger.debug("submit_ephemeral executor closed name=%s err=%s", job_label, exc)
                return None
            self._ephemeral_futures.add(fut)

        def _cleanup_ephemeral(done_fut: Future[Any]) -> None:
            with self._lock:
                self._ephemeral_futures.discard(done_fut)

        fut.add_done_callback(_cleanup_ephemeral)
        return fut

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
        cancel_cb: Callable[[], None] | None = None
        snap: dict[str, Any] | None = None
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
                    cancel_cb = self._mark_cancelled_locked(rec, default_message="作业在排队阶段已取消")
                else:
                    rec.updated_at = now_iso
            snap = rec.snapshot()
        if cancel_cb is not None:
            self._invoke_cancel_callbacks([cancel_cb])
        return snap

    def stats(self) -> dict[str, Any]:
        with self._lock:
            ns_stats: dict[str, dict[str, Any]] = {}
            queued_total = 0
            running_total = 0
            for ns, store in self._namespaces.items():
                q_cnt = sum(1 for r in store.values() if r.status == "queued" and not r.finished)
                r_cnt = sum(1 for r in store.values() if r.status == "running" and not r.finished)
                queued_total += q_cnt
                running_total += r_cnt
                meta = self._namespace_meta.get(ns) or {}
                default_prio, default_label = _DEFAULT_NAMESPACE_META.get(ns, ("normal", ns))
                ns_stats[ns] = {
                    "queued": q_cnt,
                    "running": r_cnt,
                    "retained": len(store),
                    "max_concurrency": self._concurrency_limits.get(ns, 0),
                    "priority": str(meta.get("priority") or default_prio),
                    "label": str(meta.get("label") or default_label),
                }
            eph_running = int(self._ephemeral_running)
            eph_queued = max(0, len(self._ephemeral_futures) - eph_running)
            return {
                "max_workers": self._max_workers,
                "queued_total": queued_total,
                "running_total": running_total,
                "active_total": queued_total + running_total,
                "shutdown": self._shutdown_flag,
                "ephemeral": {
                    "max_workers": self._ephemeral_max_workers,
                    "running": eph_running,
                    "queued": eph_queued,
                    "submitted_total": int(self._ephemeral_submitted_total),
                },
                "namespaces": ns_stats,
            }

    def wait_idle(
        self,
        timeout_seconds: float = 5.0,
        *,
        namespaces: set[str] | None = None,
        include_ephemeral: bool = False,
    ) -> bool:
        """等待指定命名空间（或全部）当前已提交作业执行完毕，供测试夹具在释放 DB 引擎前安全排空后台任务。"""
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while True:
            with self._lock:
                has_active = False
                if namespaces is None:
                    has_active = bool(self._active_futures) or any(bool(q) for q in self._pending_queues.values())
                else:
                    for ns in namespaces:
                        if self._running_counts.get(ns, 0) > 0:
                            has_active = True
                            break
                        q = self._pending_queues.get(ns)
                        if q:
                            has_active = True
                            break
                if include_ephemeral and (self._ephemeral_running > 0 or bool(self._ephemeral_futures)):
                    has_active = True
                pending = (
                    list(self._active_futures) + (list(self._ephemeral_futures) if include_ephemeral else [])
                )
            if not has_active:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if pending:
                wait_futures(pending, timeout=min(0.1, remaining))
            else:
                time.sleep(min(0.02, remaining))

    def shutdown(self, wait_seconds: float = 10.0) -> None:
        cancel_cbs: list[Callable[[], None]] = []
        with self._lock:
            self._shutdown_flag = True
            self._shutdown_event.set()
            for queue in self._pending_queues.values():
                while queue:
                    item = queue.popleft()
                    item.record.cancel_event.set()
                    cb = self._mark_cancelled_locked(item.record, default_message="服务停机，排队作业已取消")
                    if cb is not None:
                        cancel_cbs.append(cb)
            for store in self._namespaces.values():
                for rec in store.values():
                    if not rec.finished:
                        rec.cancel_event.set()
                        if rec.status == "queued":
                            cb = self._mark_cancelled_locked(rec, default_message="服务停机，排队作业已取消")
                            if cb is not None:
                                cancel_cbs.append(cb)
            pending = list(self._active_futures) + list(self._ephemeral_futures)
        if cancel_cbs:
            self._invoke_cancel_callbacks(cancel_cbs)
        if pending:
            wait_futures(pending, timeout=max(0.0, float(wait_seconds)))
        for ex_name, ex in (("main", self._executor), ("ephemeral", self._ephemeral_executor)):
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:
                logger.debug("background_job_manager %s executor shutdown warning: %s", ex_name, exc)


class BackgroundJobExecutorProxy:
    """非 ThreadPoolExecutor 兼容代理：对外暴露 _max_workers / .submit()，底层委托至 background_job_manager。"""

    def __init__(
        self,
        namespace: str,
        max_workers: int,
        *,
        ephemeral: bool = False,
        job_meta_resolver: Callable[[Callable[..., Any], tuple[Any, ...], dict[str, Any]], dict[str, Any]] | None = None,
        manager: BackgroundJobManager | None = None,
    ) -> None:
        self._namespace = str(namespace or "default").strip() or "default"
        self._max_workers = max(1, int(max_workers or 1))
        self._ephemeral = bool(ephemeral)
        self._job_meta_resolver = job_meta_resolver
        self._manager = manager
        self._shutdown = False

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        fut: Future[Any] = Future()
        if self._shutdown:
            self._shutdown = False
        mgr = self._manager if self._manager is not None else background_job_manager

        def _invoke() -> Any:
            if not fut.set_running_or_notify_cancel():
                return None
            try:
                res = fn(*args, **kwargs)
            except BaseException as exc:
                fut.set_exception(exc)
                raise
            fut.set_result(res)
            return res

        job_name = getattr(fn, "__name__", None) or self._namespace
        if self._ephemeral:
            sub = mgr.submit_ephemeral(
                _invoke,
                name=f"{self._namespace}:{job_name}",
                ignore_errors=True,
            )
            if sub is None:
                fut.cancel()
            return fut

        extra_meta: dict[str, Any] = {}
        if callable(self._job_meta_resolver):
            try:
                extra_meta = self._job_meta_resolver(fn, args, kwargs) or {}
            except Exception as exc:
                logger.debug("BackgroundJobExecutorProxy meta resolver skipped: %s", exc)
        user_on_cancel = extra_meta.get("on_cancel")

        def _on_queued_cancel() -> None:
            fut.cancel()
            if callable(user_on_cancel):
                user_on_cancel()

        try:
            snap = mgr.submit(
                self._namespace,
                lambda _ctx: _invoke(),
                name=str(extra_meta.get("name") or f"{self._namespace}:{job_name}"),
                dedup_key=extra_meta.get("dedup_key"),
                max_concurrency=self._max_workers,
                stoppable=bool(extra_meta.get("stoppable", True)),
                job_id=extra_meta.get("job_id"),
                cancel_event=extra_meta.get("cancel_event"),
                on_cancel=_on_queued_cancel,
            )
            if snap.get("finished") and snap.get("status") == "cancelled" and not fut.done():
                fut.cancel()
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
        return fut

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        _ = (wait, cancel_futures)
        self._shutdown = True


background_job_manager = BackgroundJobManager(max_workers=8)


# ---------------------------------------------------------------------------
# v3.0.0 (P2-1): 泛型 ManagedJobRegistry（隔离长驻守护与沙箱，严禁并入公共池）
# ---------------------------------------------------------------------------

ISOLATED_DAEMON_NAMESPACES: frozenset[str] = frozenset(
    {
        "telegram_bot",
        "telegram_user_monitor",
        "life_115_daemon",
        "local_watcher",
        "custom_plugins",
    }
)


class ManagedJobRegistry:
    """P2-1 统一泛型短作业注册中心（合并零散手写 Job Store，严格隔离长驻守护/沙箱）。

    不变量（INV-36）：
    - 严禁注册或提交 `ISOLATED_DAEMON_NAMESPACES`（含前缀 `telegram_`）中的长驻守护/沙箱；
    - 任意随机交错的 `submit` / `cancel` / `exception` / `complete` 终态序列均保证零僵尸锁，
      作业终态后 `dedup_key` 与运行态槽位 100% 释放，可立即重新提交。
    """

    def __init__(
        self,
        *,
        manager: BackgroundJobManager | None = None,
        max_history: int = 200,
    ) -> None:
        self._manager = manager
        self._max_history = max(10, int(max_history or 200))
        self._lock = threading.RLock()
        self._namespaces: dict[str, dict[str, Any]] = {}
        self._active_locks: dict[str, str] = {}  # dedup_key -> job_id
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cancel_events: dict[str, threading.Event] = {}
        self._mgr_job_ids: dict[str, str] = {}  # registry job_id -> underlying BackgroundJobManager job_id

    @staticmethod
    def assert_not_daemon_namespace(namespace: str) -> str:
        ns = str(namespace or "").strip().lower()
        if not ns:
            raise ValueError("namespace 不能为空")
        if ns in ISOLATED_DAEMON_NAMESPACES or ns.startswith("telegram_"):
            raise ValueError(f"禁止将长驻守护或沙箱 '{ns}' 并入 ManagedJobRegistry 公共池")
        return ns

    def register_namespace(self, namespace: str, *, max_concurrency: int = 1, label: str = "") -> None:
        ns = self.assert_not_daemon_namespace(namespace)
        eff_label = str(label or ns)
        with self._lock:
            self._namespaces[ns] = {
                "max_concurrency": max(1, int(max_concurrency or 1)),
                "label": eff_label,
            }
        if hasattr(self._manager, "register_namespace_meta"):
            self._manager.register_namespace_meta(ns, label=eff_label)

    def submit(
        self,
        namespace: str,
        fn: Callable[[threading.Event], Any],
        *,
        dedup_key: str | None = None,
        name: str = "",
        synchronous: bool = False,
    ) -> dict[str, Any]:
        ns = self.assert_not_daemon_namespace(namespace)
        dkey = f"{ns}:{dedup_key}" if dedup_key else None
        cancel_ev = threading.Event()
        job_id = uuid.uuid4().hex[:16]
        now_iso = _utc_now_iso()

        with self._lock:
            if dkey and dkey in self._active_locks:
                existing_id = self._active_locks[dkey]
                existing = self._jobs.get(existing_id)
                if existing is not None and not existing.get("finished"):
                    return copy.deepcopy(existing)
                self._active_locks.pop(dkey, None)

            rec: dict[str, Any] = {
                "job_id": job_id,
                "namespace": ns,
                "name": str(name or ns),
                "dedup_key": dedup_key,
                "status": "queued",
                "finished": False,
                "cancel_requested": False,
                "result": None,
                "error": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            self._jobs[job_id] = rec
            self._cancel_events[job_id] = cancel_ev
            if dkey:
                self._active_locks[dkey] = job_id
            while len(self._jobs) > self._max_history:
                old_id, old_rec = next(iter(self._jobs.items()))
                if not old_rec.get("finished"):
                    break
                self._jobs.pop(old_id, None)
                self._cancel_events.pop(old_id, None)
                self._mgr_job_ids.pop(old_id, None)
            snap = copy.deepcopy(rec)

        def _finalize(status: str, *, result: Any = None, error: str | None = None) -> None:
            with self._lock:
                cur = self._jobs.get(job_id)
                if cur is not None:
                    cur["status"] = status
                    cur["finished"] = True
                    cur["result"] = result
                    cur["error"] = error
                    cur["updated_at"] = _utc_now_iso()
                if dkey and self._active_locks.get(dkey) == job_id:
                    self._active_locks.pop(dkey, None)
                self._cancel_events.pop(job_id, None)
                self._mgr_job_ids.pop(job_id, None)

        def _runner(_ctx: Any = None) -> Any:
            with self._lock:
                cur = self._jobs.get(job_id)
                if cur is None or cur.get("finished") or cur.get("cancel_requested") or cancel_ev.is_set():
                    _finalize("cancelled")
                    return None
                cur["status"] = "running"
                cur["updated_at"] = _utc_now_iso()
            try:
                res = fn(cancel_ev)
                if cancel_ev.is_set():
                    _finalize("cancelled")
                    return None
                _finalize("completed", result=res)
                return res
            except Exception as exc:
                if cancel_ev.is_set():
                    _finalize("cancelled", error=str(exc)[:200])
                else:
                    _finalize("failed", error=str(exc)[:200])
                return None

        if synchronous:
            _runner()
            return self.get(job_id) or snap

        mgr = self._manager if self._manager is not None else background_job_manager
        max_c = int((self._namespaces.get(ns) or {}).get("max_concurrency") or 1)
        mgr_rec = mgr.submit(
            ns,
            _runner,
            name=str(name or ns),
            dedup_key=dedup_key,
            job_id=job_id,
            max_concurrency=max_c,
            persist_oplog=False,
            cancel_event=cancel_ev,
            on_cancel=lambda: _finalize("cancelled"),
        )
        mgr_jid = str((mgr_rec or {}).get("job_id") or "")
        if not mgr_jid or mgr_jid != job_id:
            # 底层管理器命中去重或丢弃：立刻回滚本次占位锁，严禁遗留僵尸 _active_locks
            with self._lock:
                if dkey and self._active_locks.get(dkey) == job_id:
                    self._active_locks.pop(dkey, None)
                self._jobs.pop(job_id, None)
                self._cancel_events.pop(job_id, None)
                existing_reg = self._jobs.get(mgr_jid) if mgr_jid else None
                if existing_reg is not None:
                    return copy.deepcopy(existing_reg)
            return copy.deepcopy(mgr_rec) if isinstance(mgr_rec, dict) else snap
        with self._lock:
            cur = self._jobs.get(job_id)
            if cur is not None and not cur.get("finished"):
                self._mgr_job_ids[job_id] = mgr_jid
        return self.get(job_id) or snap

    def cancel(self, job_id: str) -> dict[str, Any] | None:
        mgr_ns = ""
        mgr_jid = ""
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return None
            ev = self._cancel_events.get(job_id)
            if ev is not None:
                ev.set()
            rec["cancel_requested"] = True
            mgr_ns = str(rec.get("namespace") or "")
            mgr_jid = self._mgr_job_ids.get(job_id) or job_id
            if rec.get("status") == "queued" and not rec.get("finished"):
                rec["status"] = "cancelled"
                rec["finished"] = True
                rec["updated_at"] = _utc_now_iso()
                dkey = f"{rec['namespace']}:{rec['dedup_key']}" if rec.get("dedup_key") else None
                if dkey and self._active_locks.get(dkey) == job_id:
                    self._active_locks.pop(dkey, None)
                self._cancel_events.pop(job_id, None)
                self._mgr_job_ids.pop(job_id, None)
            snap = copy.deepcopy(rec)
        if mgr_ns and mgr_jid:
            mgr = self._manager if self._manager is not None else background_job_manager
            try:
                mgr.cancel(mgr_ns, mgr_jid)
            except Exception as exc:
                logger.debug("ManagedJobRegistry propagate cancel skipped ns=%s id=%s err=%s", mgr_ns, mgr_jid, exc)
        return snap

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._jobs.get(job_id)
            return copy.deepcopy(rec) if rec is not None else None

    def list_recent(self, namespace: str | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._jobs.values())
            if namespace:
                items = [x for x in items if x.get("namespace") == namespace]
            return [copy.deepcopy(x) for x in reversed(items[-max(1, int(limit)) :])]

    def active_lock_count(self) -> int:
        with self._lock:
            return len(self._active_locks)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            active = sum(1 for x in self._jobs.values() if not x.get("finished"))
            return {
                "registered_namespaces": sorted(self._namespaces.keys()),
                "isolated_daemons": sorted(ISOLATED_DAEMON_NAMESPACES),
                "total_tracked": len(self._jobs),
                "active_jobs": active,
                "active_locks": len(self._active_locks),
            }


managed_job_registry = ManagedJobRegistry(manager=background_job_manager)

