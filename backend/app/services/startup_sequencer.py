"""v2.60.0 (P2-0): 轻量三波次开机错峰编排器（基于 BackgroundJobManager + stop_event 0ms 优雅取消）。

分层原则：
- Wave 0（T=0s，`main.py` lifespan `yield` 前）：仅 Alembic 迁移、权限/遗留脱敏、脏锁/中断态清理与纯只读反代加载；
- Wave 1（T+3~8s）：轻量交互守护（TG Bot / TG 个人号 / 本地监控）与 APScheduler（IntervalTrigger 延迟 20s 首发）；
- Wave 2（T+20~45s）：重度写库/长扫描恢复（115 生活事件高频守护 → lsdir 续扫 → static 续扫）。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Callable

from app.services.background_jobs import BackgroundJobManager, JobContext, background_job_manager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StartupStep:
    name: str
    wave: int
    delay_seconds: float
    fn: Callable[[], Any]


class StartupSequencer:
    """三波次开机错峰编排器：单作业串行按时间轴推进，停机时 `stop_event.wait` 0ms 响应取消。"""

    def __init__(self, *, job_manager: BackgroundJobManager | None = None) -> None:
        self._job_manager = job_manager
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._done_event = threading.Event()
        self._done_event.set()
        self._running = False
        self._job_id: str | None = None
        self._completed: list[str] = []
        self._failed: dict[str, str] = {}
        self._pending: list[str] = []

    def _manager(self) -> BackgroundJobManager:
        return self._job_manager if self._job_manager is not None else background_job_manager

    def start(self, steps: list[StartupStep]) -> dict[str, Any]:
        ordered = sorted(
            [s for s in steps if callable(s.fn)],
            key=lambda s: (int(s.wave), max(0.0, float(s.delay_seconds))),
        )
        with self._lock:
            if self._running:
                return self._status_locked()
            self._stop_event.clear()
            self._done_event.clear()
            self._running = True
            self._completed = []
            self._failed = {}
            self._pending = [s.name for s in ordered]
            self._job_id = None

        if not ordered:
            with self._lock:
                self._running = False
                self._done_event.set()
            return self.status()

        def _on_cancel() -> None:
            self._stop_event.set()
            with self._lock:
                self._running = False
                self._done_event.set()

        def _run_waves(ctx: JobContext) -> dict[str, Any]:
            started_mono = time.monotonic()
            try:
                for idx, step in enumerate(ordered):
                    if self._stop_event.is_set() or ctx.cancelled:
                        break
                    wait_s = max(0.0, float(step.delay_seconds) - (time.monotonic() - started_mono))
                    if wait_s > 0.0 and self._stop_event.wait(wait_s):
                        break
                    if self._stop_event.is_set() or ctx.cancelled:
                        break
                    ctx.update(
                        stage=f"wave_{step.wave}",
                        done=idx,
                        total=len(ordered),
                        message=f"Wave {step.wave}: 启动 {step.name}",
                    )
                    try:
                        step.fn()
                        with self._lock:
                            self._completed.append(step.name)
                            if step.name in self._pending:
                                self._pending.remove(step.name)
                        logger.info(
                            "startup_sequencer completed wave=%s step=%s (+%.1fs)",
                            step.wave,
                            step.name,
                            time.monotonic() - started_mono,
                        )
                    except Exception as exc:
                        err_msg = str(exc)[:240] or type(exc).__name__
                        with self._lock:
                            self._failed[step.name] = err_msg
                            if step.name in self._pending:
                                self._pending.remove(step.name)
                        logger.warning(
                            "startup_sequencer step failed wave=%s step=%s err=%s",
                            step.wave,
                            step.name,
                            exc,
                            exc_info=True,
                        )
                return self.status()
            finally:
                with self._lock:
                    self._running = False
                    self._done_event.set()

        mgr = self._manager()
        try:
            snap = mgr.submit(
                "startup_sequencer",
                _run_waves,
                name="三波次开机错峰编排",
                dedup_key="app_startup_waves",
                max_concurrency=1,
                persist_oplog=False,
                cancel_event=self._stop_event,
                on_cancel=_on_cancel,
            )
            with self._lock:
                self._job_id = str(snap.get("job_id") or "") or None
        except RuntimeError as exc:
            logger.debug("startup_sequencer submit skipped (manager shutting down): %s", exc)
            with self._lock:
                self._running = False
                self._done_event.set()
        return self.status()

    def stop(self, *, wait_seconds: float = 1.0) -> None:
        self._stop_event.set()
        with self._lock:
            job_id = self._job_id
        if job_id:
            try:
                self._manager().cancel("startup_sequencer", job_id, message="服务停机，取消剩余开机波次")
            except Exception as exc:
                logger.debug("startup_sequencer cancel ignored: %s", exc)
        self._done_event.wait(timeout=max(0.0, float(wait_seconds)))
        with self._lock:
            self._running = False

    def _status_locked(self) -> dict[str, Any]:
        return {
            "running": bool(self._running),
            "stop_requested": bool(self._stop_event.is_set()),
            "job_id": self._job_id,
            "completed": list(self._completed),
            "failed": dict(self._failed),
            "pending": list(self._pending),
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()


startup_sequencer = StartupSequencer()
