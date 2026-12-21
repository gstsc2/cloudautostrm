"""v2.48.0: 全网盘通用站内写后事件直推唤醒（Internal Hook）。

原理：
当本系统完成追剧转存、分享转存、离线下载、TG 捕获转存或文件搬运时，
`cache_freshness_coordinator.notify_mutation(...)` 会将 `(account_name, affected_paths, source)` 回调至本模块。
若变更路径落入某个已启用监控源的 `dir_path` 下，按 `source_id` 经 8 秒合并防抖后自动唤醒该监控源执行整理，
让夸克 / UC / 123 / 迅雷 / 光鸭等无官方事件流的网盘也能实现近实时入库。

防死循环红线：
- 严格忽略 `source` 以 `"monitor_organize"` 开头的写事件，绝不因整理任务自身移动/改名而自触发循环。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.monitor_source import MonitorSource

logger = logging.getLogger(__name__)

DEFAULT_HOOK_DEBOUNCE_SECONDS = 8.0
_INDEX_TTL_SECONDS = 30.0
# v2.50.0 (M-14): 完整防循环白名单，防止整理/重编/广告清理/冗余清理/0%离线提交误唤醒监控源
_IGNORED_SOURCE_PREFIXES = (
    "monitor_organize",
    "library_repair",
    "variety_renumber",
    "redundant_",
    "manual_organize",
    "offline_ad_filter",
    "offline_download:submit",
    "strm_",
)

_LOCK = threading.Lock()
_SOURCE_INDEX: list[tuple[int, str, str, bool]] = []  # (source_id, account_name_lower, norm_dir_path, recursive)
_INDEX_LOADED_AT: float = 0.0
_TIMERS: dict[int, threading.Timer] = {}
_SETTLE_TIMERS: dict[int, threading.Timer] = {}
_PENDING_PATHS: dict[int, set[str]] = {}
_SETTLE_ATTEMPTS: dict[int, int] = {}
_SHUTDOWN = threading.Event()
_DISPATCH_OVERRIDE: Callable[[int, set[str]], None] | None = None
_STATS = {"matched_events": 0, "dispatched_runs": 0, "settle_rechecks": 0}


def shutdown_internal_hook(*, wait: bool = False) -> None:
    """v2.50.0 (M-16): 优雅停机钩子——取消全部挂起防抖 timer（执行已统一归口 BackgroundJobManager）。"""
    _ = wait
    _SHUTDOWN.set()
    with _LOCK:
        timers = [*_TIMERS.values(), *_SETTLE_TIMERS.values()]
        _TIMERS.clear()
        _SETTLE_TIMERS.clear()
        _PENDING_PATHS.clear()
        _SETTLE_ATTEMPTS.clear()
    for t in timers:
        try:
            t.cancel()
        except Exception as exc:
            logger.debug("cancel internal hook timer on shutdown ignored: %s", exc)


def reset_internal_hook_state(*, clear_dispatcher: bool = False) -> None:
    """复位站内直推停机哨兵与挂起定时器（用于应用重启或跨测试隔离，防止 _SHUTDOWN 遗留毒化后续调度）。"""
    global _INDEX_LOADED_AT, _SOURCE_INDEX, _DISPATCH_OVERRIDE
    with _LOCK:
        timers = [*_TIMERS.values(), *_SETTLE_TIMERS.values()]
        _TIMERS.clear()
        _SETTLE_TIMERS.clear()
        _PENDING_PATHS.clear()
        _SETTLE_ATTEMPTS.clear()
        _SOURCE_INDEX = []
        _INDEX_LOADED_AT = 0.0
        if clear_dispatcher:
            _DISPATCH_OVERRIDE = None
    for t in timers:
        try:
            t.cancel()
        except Exception as exc:
            logger.debug("cancel internal hook timer on reset ignored: %s", exc)
    _SHUTDOWN.clear()


def shutdown_internal_hook_executor(*, wait: bool = False) -> None:
    """兼容停机垫片（已归口 BackgroundJobManager.submit_ephemeral）。"""
    shutdown_internal_hook(wait=wait)


def _norm_posix(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text == "/":
        return "/"
    parts = [p for p in text.split("/") if p and p != "."]
    return "/" + "/".join(parts)


def invalidate_monitor_source_index(source_id: int | None = None, *, cancel_pending: bool = True) -> None:
    """失效路由缓存。单源变更只取消该源的防抖与停稳复检。"""
    global _INDEX_LOADED_AT
    with _LOCK:
        _INDEX_LOADED_AT = 0.0
        _SOURCE_INDEX.clear()
        if not cancel_pending:
            return
        ids = {source_id} if source_id is not None else (
            _TIMERS.keys() | _SETTLE_TIMERS.keys() | _PENDING_PATHS.keys() | _SETTLE_ATTEMPTS.keys()
        )
        for sid in ids:
            for timers in (_TIMERS, _SETTLE_TIMERS):
                timer = timers.pop(sid, None)
                if timer is not None:
                    timer.cancel()
            _PENDING_PATHS.pop(sid, None)
            _SETTLE_ATTEMPTS.pop(sid, None)


def set_internal_hook_dispatcher_for_test(fn: Callable[[int, set[str]], None] | None) -> None:
    """供隔离单测替换实际派发函数（接入新测试派发器时同步清除遗留停机标志）。"""
    global _DISPATCH_OVERRIDE
    with _LOCK:
        _DISPATCH_OVERRIDE = fn
    if fn is not None:
        _SHUTDOWN.clear()


def _load_source_index_locked(now: float) -> list[tuple[int, str, str, bool]]:
    global _SOURCE_INDEX, _INDEX_LOADED_AT
    if _INDEX_LOADED_AT > 0 and (now - _INDEX_LOADED_AT) < _INDEX_TTL_SECONDS:
        return list(_SOURCE_INDEX)
    items: list[tuple[int, str, str, bool]] = []
    try:
        with SessionLocal() as db:
            rows = db.scalars(
                select(MonitorSource).where(
                    MonitorSource.enabled.is_(True),
                    MonitorSource.poll_seconds > 0,
                    MonitorSource.source_type != "local",
                )
            ).all()
            for row in rows:
                acc = str(row.account_name or "").strip().lower()
                if not acc:
                    continue
                items.append((int(row.id), acc, _norm_posix(row.dir_path), bool(row.recursive)))
    except Exception as exc:
        logger.debug("monitor internal hook index reload failed: %s", exc)
        return list(_SOURCE_INDEX)
    _SOURCE_INDEX = items
    _INDEX_LOADED_AT = now
    return list(items)


def _path_matches_source(mutated_path: str, source_dir: str, *, recursive: bool) -> bool:
    if source_dir == "/":
        return True if recursive else (mutated_path == "/" or mutated_path.count("/") <= 1)
    if mutated_path == source_dir:
        return True
    if mutated_path.startswith(source_dir + "/"):
        if recursive:
            return True
        rel = mutated_path[len(source_dir) + 1 :]
        return "/" not in rel
    return False


def _rel_dir_from_mutation(mutated_path: str, source_dir: str) -> str:
    if mutated_path == source_dir or source_dir == "/":
        return mutated_path.lstrip("/") if source_dir == "/" else ""
    if mutated_path.startswith(source_dir + "/"):
        return mutated_path[len(source_dir) + 1 :].strip("/")
    return ""


def _flush_hook(source_id: int) -> None:
    with _LOCK:
        if isinstance(threading.current_thread(), threading.Timer) and _TIMERS.get(source_id) is not threading.current_thread():
            return
        _TIMERS.pop(int(source_id), None)
        rel_dirs = _PENDING_PATHS.pop(int(source_id), set())
        dispatch = _DISPATCH_OVERRIDE
        _STATS["dispatched_runs"] += 1

    def _run() -> None:
        try:
            if dispatch is not None:
                dispatch(int(source_id), set(rel_dirs))
                return
            from app.extensions.runtime.monitor_organize_scheduler import run_monitor_source

            run_monitor_source(int(source_id), trigger="internal_hook", dirty_rel_dirs=set(rel_dirs) if rel_dirs else None)
        except Exception as exc:
            logger.warning("monitor internal hook dispatch failed source_id=%s err=%s", source_id, exc)

    try:
        if _SHUTDOWN.is_set():
            return
        from app.services.background_jobs import background_job_manager

        background_job_manager.submit_ephemeral(_run, name=f"monitor-internal-hook-{source_id}")
    except RuntimeError as exc:
        logger.debug("monitor internal hook executor closed: %s", exc)


def on_drive_mutation(
    *,
    account_name: str,
    affected_paths: list[str] | tuple[str, ...] | set[str],
    source: str = "",
    debounce_seconds: float | None = None,
) -> list[int]:
    """接收站内云盘写后事件，匹配命中的监控源并安排防抖唤醒。返回命中的 `source_id` 列表。"""
    src_tag = str(source or "").strip().lower()
    if any(src_tag.startswith(pfx) for pfx in _IGNORED_SOURCE_PREFIXES):
        return []
    acc_lower = str(account_name or "").strip().lower()
    if not acc_lower or not affected_paths:
        return []

    norm_paths = [_norm_posix(p) for p in affected_paths if str(p or "").strip()]
    if not norm_paths:
        return []

    now = time.monotonic()
    delay = (
        0.05
        if (os.getenv("XXM_TESTING") == "1" and debounce_seconds is None)
        else max(0.05, float(DEFAULT_HOOK_DEBOUNCE_SECONDS if debounce_seconds is None else debounce_seconds))
    )
    matched_ids: list[int] = []
    with _LOCK:
        if _SHUTDOWN.is_set():
            return []
        index = _load_source_index_locked(now)
        for sid, idx_acc, idx_dir, idx_rec in index:
            if idx_acc != acc_lower:
                continue
            hit_rels: set[str] = set()
            matched = False
            for mp in norm_paths:
                if _path_matches_source(mp, idx_dir, recursive=idx_rec):
                    matched = True
                    hit_rels.add(_rel_dir_from_mutation(mp, idx_dir) if idx_rec else "")
            if not matched:
                continue
            matched_ids.append(sid)
            _STATS["matched_events"] += 1
            bucket = _PENDING_PATHS.setdefault(sid, set())
            bucket.update(hit_rels)
            prev = _TIMERS.pop(sid, None)
            if prev is not None:
                prev.cancel()
            timer = threading.Timer(delay, _flush_hook, args=(sid,))
            timer.daemon = True
            _TIMERS[sid] = timer
            timer.start()
    return matched_ids


def reset_settle_recheck_attempts(source_id: int) -> None:
    """全部文件已停稳后复位该监控源的延迟复检计数。"""
    with _LOCK:
        _SETTLE_ATTEMPTS.pop(int(source_id), None)


def _flush_settle_recheck(source_id: int, delay_seconds: float, max_attempts: int) -> None:
    sid = int(source_id)
    with _LOCK:
        if _SETTLE_TIMERS.get(sid) is not threading.current_thread():
            return
        _SETTLE_TIMERS.pop(sid, None)
        dispatch = _DISPATCH_OVERRIDE
        _STATS["settle_rechecks"] += 1

    def _run() -> None:
        try:
            if dispatch is not None:
                dispatch(sid, set())
                return
            from app.services.monitor_organize.runner import is_task_running
            from app.extensions.runtime.monitor_organize_scheduler import run_monitor_source

            with SessionLocal() as db:
                from app.models.monitor_organize_task import MonitorOrganizeTask

                tids = db.scalars(select(MonitorOrganizeTask.id).join(MonitorSource).where(
                    MonitorSource.id == sid, MonitorSource.enabled.is_(True), MonitorSource.poll_seconds > 0,
                    MonitorOrganizeTask.enabled.is_(True),
                )).all()
            if not tids:
                return
            if any(is_task_running(tid) for tid in tids):
                schedule_settle_recheck(sid, delay_seconds=delay_seconds, max_attempts=max_attempts, allow_in_testing=True)
                return
            run_monitor_source(sid, trigger="settle_recheck")
        except Exception as exc:
            logger.warning("monitor settle_recheck dispatch failed source_id=%s err=%s", sid, exc)

    try:
        if _SHUTDOWN.is_set():
            return
        from app.services.background_jobs import background_job_manager

        background_job_manager.submit_ephemeral(_run, name=f"monitor-settle-recheck-{sid}")
    except RuntimeError as exc:
        logger.debug("monitor settle_recheck executor closed: %s", exc)


def schedule_settle_recheck(
    source_id: int,
    *,
    delay_seconds: float = 20.0,
    max_attempts: int = 3,
    allow_in_testing: bool = False,
) -> bool:
    """v3.3.0 WP-6: 独立于写入防抖定时器，为未停稳文件安排防抖延迟复检。

    在 `XXM_TESTING == "1"` 下默认关闭（除非显式 `allow_in_testing=True`），守住 INV-44 与防单测炸库。
    """
    if _SHUTDOWN.is_set():
        return False
    if os.getenv("XXM_TESTING") == "1" and not allow_in_testing:
        return False
    sid = int(source_id)
    cap = max(1, int(max_attempts or 3))
    delay = max(0.05, float(delay_seconds or 20.0))
    with _LOCK:
        if _SHUTDOWN.is_set():
            return False
        cur = int(_SETTLE_ATTEMPTS.get(sid, 0))
        if cur >= cap:
            return False
        if sid in _SETTLE_TIMERS:
            return True
        _SETTLE_ATTEMPTS[sid] = cur + 1
        timer = threading.Timer(delay, _flush_settle_recheck, args=(sid, delay, cap))
        timer.daemon = True
        _SETTLE_TIMERS[sid] = timer
        timer.start()
    return True


def get_internal_hook_stats() -> dict[str, Any]:
    with _LOCK:
        return {
            "matched_events": int(_STATS["matched_events"]),
            "dispatched_runs": int(_STATS["dispatched_runs"]),
            "settle_rechecks": int(_STATS["settle_rechecks"]),
            "pending_sources": sorted(_TIMERS.keys() | _SETTLE_TIMERS.keys()),
        }
