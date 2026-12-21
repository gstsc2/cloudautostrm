"""v2.60.0 (P2-0) / v3.3.1: 轻量三波次开机错峰编排器（基于 BackgroundJobManager + stop_event 0ms 优雅取消 + 空操作免干等）。

分层原则：
- Wave 0（T=0s，`main.py` lifespan `yield` 前）：仅 Alembic 迁移、权限/遗留脱敏、脏锁/中断态清理与纯只读反代加载；
- Wave 1（T+3~8s）：轻量交互守护（TG Bot / TG 个人号 / 本地监控）与 APScheduler（IntervalTrigger 延迟 20s 首发）；
- Wave 2（T+20~48s）：重度写库/长扫描恢复（进入休眠前先做 <1ms 只读 `should_run` 预判，无需执行则立标 `skipped_noop` 免干等）。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Callable

from app.services.background_jobs import BackgroundJobManager, JobContext, background_job_manager
from app.services.drama_slot_v2_discovery import pending_task

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StartupStep:
    name: str
    wave: int
    delay_seconds: float
    fn: Callable[[], Any]
    should_run: Callable[[], bool] | None = None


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
        self._skipped_noop: list[str] = []
        self._failed: dict[str, str] = {}
        self._pending: list[str] = []

    def _manager(self) -> BackgroundJobManager:
        return self._job_manager if self._job_manager is not None else background_job_manager

    def start(self, steps: list[StartupStep]) -> dict[str, Any]:
        scheduler_step = next((s for s in steps if s.name == "task_scheduler"), None)
        if scheduler_step:
            steps = [*steps, StartupStep("license_heartbeat", 1, scheduler_step.delay_seconds, register_license_heartbeat)]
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
            self._skipped_noop = []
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
                    if callable(step.should_run):
                        need_run = True
                        try:
                            need_run = bool(step.should_run())
                        except Exception as pre_exc:
                            logger.debug("startup_sequencer should_run fallback True step=%s err=%s", step.name, pre_exc)
                            need_run = True
                        if not need_run:
                            with self._lock:
                                self._skipped_noop.append(step.name)
                                if step.name in self._pending:
                                    self._pending.remove(step.name)
                            logger.info("startup_sequencer skipped_noop wave=%s step=%s", step.wave, step.name)
                            continue
                    wait_s = max(0.0, float(step.delay_seconds) - (time.monotonic() - started_mono))
                    if wait_s > 0.0:
                        ctx.update(
                            stage=f"wave_{step.wave}_wait",
                            done=idx,
                            total=len(ordered),
                            message=f"Wave {step.wave}: 错峰等待中（剩余 {max(1, int(round(wait_s)))}s）",
                        )
                        if self._stop_event.wait(wait_s):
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
            "skipped_noop": list(self._skipped_noop),
            "failed": dict(self._failed),
            "pending": list(self._pending),
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()


startup_sequencer = StartupSequencer()


def should_run_wave2_drama_slots() -> bool:
    from app.db.session import SessionLocal
    from app.services.drama_slot_cutover_recovery import pending_recovery

    with SessionLocal() as db:
        return pending_recovery(db) or pending_task(db) is not None


def run_wave2_drama_slots():
    from app.db.session import SessionLocal
    from app.services.drama_slot_cutover_recovery import recover_slot_cutovers
    from app.services.drama_slot_v2_backfill import run_backfill

    def migrate(ctx):
        while recover_slot_cutovers(SessionLocal)["pending"]:
            if ctx.cancelled or startup_sequencer._stop_event.wait(1):
                return {"batches": 0}
        return run_backfill(SessionLocal, cancelled=lambda: ctx.cancelled or startup_sequencer._stop_event.is_set())

    return background_job_manager.submit(
        "drama_slot_backfill", migrate, name="追剧分集进度核验", dedup_key="drama_slot_backfill",
        max_concurrency=1, persist_oplog=False,
    )


def should_run_wave2_life_115() -> bool:
    """<1ms 只读预判：是否存在启用中的 115 账号。"""
    from sqlalchemy import select
    from app.db.session import SessionLocal
    from app.models.drive_account import DriveAccount

    with SessionLocal() as db:
        row = db.execute(
            select(DriveAccount.id).where(DriveAccount.drive_type == "115", DriveAccount.enabled.is_(True)).limit(1)
        ).first()
        return row is not None


def should_run_wave2_recover_lsdir() -> bool:
    """<1ms 只读预判：是否存在有未完成断点需要续扫的活跃账号。"""
    from app.db.session import SessionLocal
    from app.models.drive_account import DriveAccount
    from app.services.drive_account_lsdir_scan import (
        extract_dl302_cache_base_path,
        extract_dl302_static_cache_base_path,
        extract_dl302_strm_scan_base_path,
        load_lsdir_scan_state,
    )

    with SessionLocal() as db:
        accounts = (
            db.query(DriveAccount)
            .filter(DriveAccount.enabled.is_(True), DriveAccount.runtime_status == "active")
            .all()
        )
    for acc in accounts:
        base_path = (
            extract_dl302_cache_base_path(acc)
            or extract_dl302_strm_scan_base_path(acc)
            or extract_dl302_static_cache_base_path(acc)
        )
        if not base_path:
            continue
        state = load_lsdir_scan_state(int(acc.id), str(acc.drive_type or ""))
        if not state or str(state.get("status") or "") not in ("completed", "done"):
            return True
    return False


def should_run_wave2_strm_manifest_migration() -> bool:
    """<1ms 只读预判：是否存在未迁移完的旧 `.manifest.json`。"""
    from app.db.session import SessionLocal
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts.manifest_store import is_legacy_manifest_pending_migration

    with SessionLocal() as db:
        cfg = strm.load_effective_strm_config(db)
    root_dir = str(cfg.get("strm_root_dir") or "").strip()
    if not root_dir:
        return False
    mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
    return bool(is_legacy_manifest_pending_migration(root_dir, mode))


def should_run_wave2_dl302_db_migration() -> bool:
    """<1ms 只读预判：是否存在未完成迁移的旧 `dl302.db`。"""
    from app.db.session import SessionLocal
    from app.services.cas_db_migration import get_migration_state, resolve_legacy_dl302_db_path

    lp = resolve_legacy_dl302_db_path()
    if not (lp.is_file() and not lp.is_symlink()):
        return False
    with SessionLocal() as db:
        st = get_migration_state(db)
        return str(st.get("state") or "") != "done"


def should_run_wave2_recover_static_scans() -> bool:
    """<1ms 只读预判：是否存在待续扫的静态路径活跃账号。"""
    from app.db.session import SessionLocal
    from app.models.drive_account import DriveAccount
    from app.services.drive_account_lsdir_scan import (
        _build_static_signature,
        extract_dl302_static_cache_base_path,
        should_rescan_static_path,
    )

    with SessionLocal() as db:
        accounts = (
            db.query(DriveAccount)
            .filter(DriveAccount.enabled.is_(True), DriveAccount.runtime_status == "active")
            .all()
        )
    for acc in accounts:
        sp = extract_dl302_static_cache_base_path(acc)
        if sp and should_rescan_static_path(
            int(acc.id),
            str(acc.drive_type or ""),
            static_path=sp,
            signature=_build_static_signature(int(acc.id), str(acc.drive_type or ""), sp),
        ):
            return True
    return False


def run_wave2_storage_mutations():
    from app.services.storage_mutation_retirement import run_wave2_recovery

    return run_wave2_recovery(cancel_event=startup_sequencer._stop_event)


def run_wave2_strm_manifest_migration_step() -> dict[str, Any]:
    """Wave 2 (GAP-09): 可中断分块迁移旧 `.manifest.json` 至 `strm_manifest_entries`，绝不阻塞 Wave 0。"""
    from app.services.dl302_strm_parts.manifest_store import run_wave2_strm_manifest_migration

    return run_wave2_strm_manifest_migration(cancel_event=startup_sequencer._stop_event)


def run_wave1_hydrate_playback_write_budget() -> None:
    """Wave 1: 从持久化配置恢复播放写频控预算，并同步为存量老库签发零外网 60 天过渡凭据。"""
    from app.db.runtime import session_scope
    from app.services import license_runtime
    from app.services.routing_orchestration import hydrate_playback_write_budget_from_db

    with session_scope(auto_commit=False) as sdb:
        hydrate_playback_write_budget_from_db(sdb)
    try:
        license_runtime.ensure_offline_legacy_grace()
    except Exception as exc:
        logger.warning("Wave 1 存量过渡凭据初始化异常: %s", exc)


def run_wave2_dl302_db_migration_step() -> dict[str, Any]:
    """Wave 2 (v3.0.0): 分块回填旧 `dl302.db` 3 表至主库并 0-diff 原子切主归档，绝不阻塞 Wave 0。"""
    from app.services.cas_db_migration import run_wave2_dl302_db_migration

    return run_wave2_dl302_db_migration(cancel_event=startup_sequencer._stop_event)


def reconcile_zombie_cas_tasks_wave0() -> dict[str, Any]:
    """Wave 0 启动自愈：清理 dl302.db 残留的 pending/running 僵尸 CAS 任务（external 不可达时静默跳过）。"""
    from app.services import core_client

    try:
        return core_client.reconcile_zombie_cas_tasks_on_startup()
    except Exception as exc:
        logger.warning("Wave 0 CAS 僵尸任务自愈异常: %s", exc)
        return {"ok": False, "error": str(exc)[:140]}


def register_license_heartbeat():
    """Use the existing scheduler, leaving the startup worker idle between checks."""
    import secrets
    from datetime import datetime, timedelta, timezone
    from app.extensions.runtime.task_scheduler import task_scheduler_manager
    from app.services import license_runtime, pro_engine_bridge

    scheduler = task_scheduler_manager.scheduler
    if scheduler is not None and pro_engine_bridge.hook():
        now = datetime.now(timezone.utc)
        first = now + timedelta(seconds=60 + secrets.randbelow(121))
        scheduler.add_job(license_runtime.periodic_heartbeat, "interval", hours=24,
                          next_run_time=first, id="license_heartbeat_v2", replace_existing=True,
                          max_instances=1, coalesce=True)
        scheduler.add_job(license_runtime.periodic_rules_refresh, "interval", hours=24,
                          start_date=now + timedelta(seconds=90), id="license_rules_bundle_refresh",
                          coalesce=True, max_instances=1, misfire_grace_time=3600, replace_existing=True)
