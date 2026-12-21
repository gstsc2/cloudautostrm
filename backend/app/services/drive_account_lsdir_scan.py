from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterator

from sqlalchemy import delete, select

from app.core.settings import settings
from app.db.session import SessionLocal, is_lock_error
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.drive_account_lsdir_cache import (
    _delete_drive_account_lsdir_cache_descendants_by_path,
    delete_drive_account_lsdir_cache_by_account,
    delete_drive_account_lsdir_cache_by_path,
    delete_drive_account_lsdir_cache_subtree_by_path,
    get_drive_account_lsdir_cache_subtree_freshness,
    is_path_excluded,
    is_same_or_child_path,
    _join_full_path,
    _normalize_parent_path,
    upsert_drive_account_lsdir_items,
)
from app.services.lsdir_engine.scan_checkpoint_state import _resolve_dir_fid as _resolve_dir_fid
from app.services.drive_account_lsdir_static_state import (
    clear_lsdir_scan_state,
    clear_static_scan_state,
    get_lsdir_checkpoint_summary,
    load_lsdir_scan_checkpoint,
    mark_lsdir_scan_completed,
    mark_lsdir_scan_failed,
    mark_lsdir_scan_paused,
    mark_lsdir_scan_running,
    mark_static_scan_completed,
    mark_static_scan_failed,
    mark_static_scan_running,
    load_lsdir_scan_state,
    save_lsdir_scan_checkpoint,
    should_rescan_lsdir_path,
    should_rescan_static_path,
)
from app.services import drive_account_lsdir_refresh_status as refresh_status
from app.services.account_write_coordinator import (
    find_overlapping_active_writes,
    get_write_epoch,
    normalize_account_key,
    wait_until_writes_clear,
)
from app.services.drive_accounts import utc_naive_now
from app.services.dl302_settings import (
    normalize_account_posix_paths,
    extract_dl302_cache_base_path,
    extract_dl302_cache_base_paths,
    extract_dl302_static_cache_base_path,
    extract_dl302_strm_scan_base_path,
    extract_dl302_strm_scan_base_paths,
    get_or_create_dl302_setting,
    load_dl302_config,
)
from app.services.dl302_strm_parts import targeted as targeted_strm


logger = logging.getLogger(__name__)


def _with_lock_retry(fn, *, attempts: int = 4, base_delay: float = 0.4):
    """R2-21: SQLite 短暂写锁冲突重试助手（参考 tmdb_cache / sync_executor_dl302）。"""
    last: Exception | None = None
    for idx in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if not is_lock_error(exc) or idx >= attempts - 1:
                raise
            time.sleep(base_delay * (idx + 1))
    if last is not None:
        raise last
    return None

_running_accounts: set[int] = set()
_running_accounts_lock = threading.Lock()
# v2.42.0: 追剧后定向缓存刷新遇忙不丢弃，暂存队列待当前扫描完成后自动补刷
_active_targeted: dict[int, dict[str, Any]] = {}
_pending_targeted_scans: dict[int, list[dict[str, Any]]] = {}


def is_account_scan_running(account_id: int) -> bool:
    """v2.46.2: 查询指定账号当前是否正在后台执行目录缓存扫盘。"""
    with _running_accounts_lock:
        return int(account_id) in _running_accounts


def get_running_scan_account_ids() -> set[int]:
    """v2.46.2: 返回当前进程内正在活跃扫盘的全部账号 ID 集合（线程安全快照）。"""
    with _running_accounts_lock:
        return set(_running_accounts)


def _resolve_lsdir_scan_max_concurrency() -> int:
    """按数据库驱动解析扫盘全局并发上限：SQLite 默认/上限 2（防写锁争用），MySQL 上限 4。"""
    from app.db.session import driver as db_driver

    raw = max(1, int(getattr(settings, "drive_account_lsdir_scan_max_concurrency", 2) or 2))
    is_sqlite = str(getattr(db_driver, "name", "") or "").lower().startswith("sqlite")
    cap = 2 if is_sqlite else 4
    return max(1, min(raw, cap))


@contextmanager
def _release_and_drain(account_key: int):
    with _running_accounts_lock:
        _running_accounts.discard(account_key)
        _active_targeted.pop(account_key, None)
    try:
        yield
    finally:
        _drain_pending_targeted_scan(account_key)


def _submit_lsdir_scan_job(
    account_key: int,
    *,
    name: str,
    runner: Any,
) -> bool:
    """将账号目录扫盘提交至 BackgroundJobManager("lsdir_scan") 统一排队限流（零裸线程）。"""
    from app.services.background_jobs import background_job_manager

    cancelled = False

    def _on_queued_cancel() -> None:
        nonlocal cancelled
        if cancelled:
            return
        cancelled = True
        with _release_and_drain(account_key):
            try:
                refresh_status.mark_failed(account_key, error="cancelled")
            except Exception as exc:
                logger.debug("lsdir queued cancel status update skipped account_id=%s err=%s", account_key, exc)

    try:
        background_job_manager.submit(
            "lsdir_scan",
            runner,
            name=name,
            # 账号互斥已去重。上一任务退出前提交续刷时不能被管理器吞掉。
            max_concurrency=_resolve_lsdir_scan_max_concurrency(),
            timeout_seconds=86400.0,
            stoppable=True,
            persist_oplog=False,
            on_cancel=_on_queued_cancel,
        )
        return not cancelled
    except RuntimeError as exc:
        logger.warning("lsdir scan submit skipped (manager shutting down) account_id=%s err=%s", account_key, exc)
        _on_queued_cancel()
        return False


def _invoke_targeted_scan_worker(
    account_key: int,
    source: str,
    savepath: str,
    rel_dirs: list[str],
    recursive_savepath: bool,
    allow_static_path_rescan: bool,
    include_static_base: bool,
    *,
    include_cas_root_dir: bool = False,
    status_kind: str = "",
    job_ctx: Any = None,
    force_empty_overwrite: bool = False,
    trigger_strm: bool = True,
    include_existing: bool = False,
) -> None:
    """兼容单测直接 monkeypatch `_scan_drive_account_targeted_worker` 为 7 位置参数签名。"""
    args = (account_key, source, savepath, rel_dirs, recursive_savepath, allow_static_path_rescan, include_static_base)
    if _scan_drive_account_targeted_worker is _DEFAULT_TARGETED_SCAN_WORKER:
        _scan_drive_account_targeted_worker(
            *args, include_cas_root_dir=include_cas_root_dir, status_kind=status_kind, trigger_strm=trigger_strm,
            job_ctx=job_ctx, force_empty_overwrite=bool(force_empty_overwrite), include_existing=include_existing,
        )
        return
    try:
        _scan_drive_account_targeted_worker(*args)
    finally:
        if job_ctx is not None:
            job_ctx.finish(status="completed", stage="done", message="done")


def _drain_pending_targeted_scan(account_id: int) -> bool:
    """扫描结束后若该账号有遇忙排队的定向刷新，立即通过 BackgroundJobManager 拉起下一批补刷。"""
    account_key = int(account_id)
    with _running_accounts_lock:
        if account_key in _running_accounts:
            return False
        q = _pending_targeted_scans.get(account_key)
        if not q:
            return False
        next_job = q.pop(0)
        if not q:
            _pending_targeted_scans.pop(account_key, None)
        _running_accounts.add(account_key)
        _active_targeted[account_key] = next_job
        refresh_status.set_targeted_queue_depth(account_key, len(q))
    return _submit_targeted_job(account_key, next_job)


def _submit_targeted_job(account_key: int, next_job: dict[str, Any]) -> bool:
    job_source = str(next_job.get("source") or "queued_drain")
    job_savepath = str(next_job.get("savepath") or "/")
    job_rel_dirs = list(next_job.get("relative_dir_paths") or [])
    job_recursive = bool(next_job.get("recursive_savepath"))
    if job_source == "aba_dirty_rescan" and job_savepath == "/" and not job_recursive and len(job_rel_dirs) == 1:
        # A relative ABA receipt names one exact directory, never authorize a root listing.
        job_savepath, job_rel_dirs = _normalize_parent_path(job_rel_dirs[0]), []
    job_allow_static = bool(next_job.get("allow_static_path_rescan"))
    job_include_static = bool(next_job.get("include_static_base"))
    job_include_cas = bool(next_job.get("include_cas_root_dir", False))
    job_status_kind = str(next_job.get("status_kind") or refresh_status.KIND_TARGETED)
    job_force_empty = bool(next_job.get("force_empty_overwrite", False))
    refresh_status.mark_queued(
        account_key,
        kind=job_status_kind,
        source=job_source,
        savepath=job_savepath,
        target_dirs=len(job_rel_dirs),
    )
    return _submit_lsdir_scan_job(
        account_key,
        name=f"目录定向续刷（账号 #{account_key}）",
        runner=lambda ctx: _invoke_targeted_scan_worker(
            account_key,
            job_source,
            job_savepath,
            job_rel_dirs,
            job_recursive,
            job_allow_static,
            job_include_static,
            include_cas_root_dir=job_include_cas,
            status_kind=job_status_kind,
            job_ctx=ctx,
            force_empty_overwrite=job_force_empty,
            trigger_strm=bool(next_job.get("trigger_strm", True)),
            include_existing=bool(next_job.get("include_existing")),
        ),
    )


_last_request_at: dict[int, float] = {}
_last_request_lock = threading.Lock()

# 全局后台扫盘并发闸门（防止多盘首次同时登录并发扫盘打爆出口 IP 或争抢 SQLite 写锁）
_global_scan_slots_lock = threading.Lock()
_global_scan_slots_cond = threading.Condition(_global_scan_slots_lock)
_global_scan_active_count = 0

# 分网盘默认扫盘速率（req/s）；v2.46.1 统一对齐 lsdir_engine.profiles 独立策略
_DRIVE_DEFAULT_SCAN_RPS: dict[str, float] = {
    "115": 1.2,
    "baidu": 1.5,
    "quark": 1.0,
    "uc": 1.0,
    "aliyun": 1.2,
    "123pan": 2.5,
    "cloud139": 2.0,
    "cloud189": 3.0,
    "xunlei": 1.5,
    "guangya": 1.5,
}
_MIN_ADAPTIVE_SCAN_RPS = 0.03
_CHECKPOINT_SAVE_INTERVAL = 100
_MAX_CONSECUTIVE_DIR_FAILURES = 5
_LSDIR_RETRY_BACKOFFS: tuple[float, ...] = (3.0, 10.0, 25.0)
_DEAD_LETTER_RECOVERY_ROUNDS = 2
_DEAD_LETTER_COOLDOWNS: tuple[float, ...] = (10.0, 20.0)

_account_pause_lock = threading.Lock()
_account_pause_events: dict[int, threading.Event] = {}


def _get_account_pause_event(account_id: int) -> threading.Event:
    key = int(account_id)
    with _account_pause_lock:
        ev = _account_pause_events.get(key)
        if ev is None:
            ev = threading.Event()
            _account_pause_events[key] = ev
        return ev


def request_account_scan_pause(account_id: int) -> None:
    """请求正在扫盘的指定账号安全暂停并落盘当前断点。"""
    _get_account_pause_event(account_id).set()


def pause_all_running_scans() -> list[int]:
    """P1-3 (M-16): 停机钩子——向所有运行中的扫盘账号发出协作暂停信号以安全落盘断点。"""
    with _running_accounts_lock:
        active_ids = list(_running_accounts)
    for aid in active_ids:
        request_account_scan_pause(aid)
    return active_ids


def clear_account_scan_pause(account_id: int) -> None:
    """开始新一轮扫盘前复位账号暂停信号。"""
    _get_account_pause_event(account_id).clear()


def _is_pause_requested(account_id: int, cancel_event: threading.Event | None) -> bool:
    if cancel_event is not None and cancel_event.is_set():
        return True
    return _get_account_pause_event(account_id).is_set()


@contextmanager
def _acquire_global_scan_slot(account_id: int, source: str) -> Iterator[None]:
    """跨账号全局扫盘并发闸门，超过上限的账号自动排队等待而不丢弃任务。"""
    global _global_scan_active_count
    max_conc = max(1, int(getattr(settings, "drive_account_lsdir_scan_max_concurrency", 2) or 2))
    waited = False
    with _global_scan_slots_cond:
        while _global_scan_active_count >= max_conc:
            if not waited:
                waited = True
                logger.info(
                    "drive account lsdir scan queued by global concurrency limit=%s active=%s account_id=%s source=%s",
                    max_conc,
                    _global_scan_active_count,
                    account_id,
                    source,
                )
            _global_scan_slots_cond.wait(timeout=1.0)
            max_conc = max(1, int(getattr(settings, "drive_account_lsdir_scan_max_concurrency", 2) or 2))
        _global_scan_active_count += 1
    try:
        yield
    finally:
        with _global_scan_slots_cond:
            _global_scan_active_count = max(0, _global_scan_active_count - 1)
            _global_scan_slots_cond.notify()


def _resolve_initial_scan_rps(
    drive_type: str,
    *,
    request_interval_sec: float | None = None,
    runtime_config: dict[str, Any] | None = None,
) -> float:
    from app.services.lsdir_engine.profiles import resolve_effective_scan_settings

    eff = resolve_effective_scan_settings(
        drive_type,
        runtime_config=runtime_config,
        request_interval_sec=request_interval_sec,
    )
    return eff.rps


def _is_fatal_auth_error(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    return any(
        tok in msg
        for tok in (
            "401",
            "unauthorized",
            "cookie失效",
            "cookie 失效",
            "cookie已失效",
            "登录失效",
            "登录已失效",
            "未登录",
            "token expired",
            "invalid token",
            "请重新登录",
            "account_unavailable",
        )
    )


class _LocalDbPersistError(RuntimeError):
    """目录列表已从网盘成功取回，但写入本地数据库失败（连接池耗尽/锁等待/连接断开）。

    与上游网盘限流/风控无关：不得据此降低网盘请求速率，也不计入网盘连续失败熔断。
    """


_LOCAL_DB_BACKOFFS: tuple[float, ...] = (1.0, 3.0, 8.0, 20.0)
_MAX_LOCAL_DB_REQUEUE_PER_DIR = 2
_MAX_CONSECUTIVE_LOCAL_DB_FAILURES = 10
_LOCAL_DB_ERROR_MARKERS = (
    "queuepool limit",
    "database is locked",
    "lock wait timeout",
    "deadlock found",
    "mysql server has gone away",
    "lost connection to mysql",
    "can't connect to mysql",
)


def _is_local_db_error(exc: BaseException | None) -> bool:
    """判断是否为本地数据库层异常（含 SQLAlchemy QueuePool TimeoutError），沿异常链递归检测。"""
    from sqlalchemy.exc import SQLAlchemyError

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (SQLAlchemyError, _LocalDbPersistError)):
            return True
        mod = str(type(cur).__module__ or "").lower()
        if mod.startswith(("sqlalchemy", "pymysql", "sqlite3")):
            return True
        msg = str(cur or "").lower()
        if any(marker in msg for marker in _LOCAL_DB_ERROR_MARKERS):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _persist_with_local_db_backoff(fn, *, is_paused, delays: tuple[float, ...]):
    """写库带本地 DB 异常短退避重试；耗尽后包装为 _LocalDbPersistError，避免被外层误判为网盘限流。"""
    from sqlalchemy.exc import DataError, IntegrityError

    for idx in range(len(delays) + 1):
        try:
            return _with_lock_retry(fn)
        except Exception as exc:
            if not _is_local_db_error(exc):
                raise
            # v2.55.0 / M-19: 确定性唯一键约束冲突或超长数据错误（MySQL 1062 / 1406）立即快速失败，绝不盲目退避或重复打网盘
            cause = getattr(exc, "__cause__", None)
            if isinstance(exc, (IntegrityError, DataError)) or isinstance(cause, (IntegrityError, DataError)):
                err = _LocalDbPersistError(f"local db deterministic error: {exc}")
                setattr(err, "deterministic", True)
                raise err from exc
            if idx >= len(delays) or is_paused():
                raise _LocalDbPersistError(f"local db persist failed: {exc}") from exc
            logger.warning(
                "lsdir scan local db error (not upstream rate-limit) retry=%s/%s sleep=%.2fs err=%s",
                idx + 1,
                len(delays),
                delays[idx],
                exc,
            )
            sleep_end = time.monotonic() + delays[idx]
            while time.monotonic() < sleep_end and not is_paused():
                time.sleep(min(0.2, max(0.0, sleep_end - time.monotonic())))
    raise _LocalDbPersistError("local db persist failed")


def _is_rate_limit_or_transient_error(exc: Exception) -> bool:
    if _is_local_db_error(exc):
        return False
    msg = str(exc or "").lower()
    return any(
        tok in msg
        for tok in (
            "429",
            "too many requests",
            "rate limit",
            "ratelimit",
            "frequency",
            "频繁",
            "限流",
            "风控",
            "稍后再试",
            "请稍候",
            "busy",
            "timeout",
            "timed out",
            "connection",
            "reset by peer",
            "temporarily",
            "502",
            "503",
            "504",
            "code=99",
            "errno=99",
            "code=31000",
            "code=40501",
        )
    )


def _serialize_queue_for_checkpoint(queue: deque[tuple[str, TargetPathSpec]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for fid, spec in queue:
        out.append(
            {
                "fid": str(fid),
                "full_path": str(spec.full_path),
                "recursive": bool(spec.recursive),
                "is_static": bool(spec.is_static),
                "excluded_subtrees": list(spec.excluded_subtrees),
            }
        )
    return out


def _deserialize_queue_from_checkpoint(raw_items: list[Any]) -> deque[tuple[str, TargetPathSpec]]:
    q: deque[tuple[str, TargetPathSpec]] = deque()
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        fid = str(it.get("fid") or "").strip()
        full_path = str(it.get("full_path") or "").strip()
        if not fid or not full_path:
            continue
        excl = tuple(str(x) for x in (it.get("excluded_subtrees") or []) if str(x or "").strip())
        q.append(
            (
                fid,
                TargetPathSpec(
                    full_path=_normalize_parent_path(full_path),
                    recursive=bool(it.get("recursive", True)),
                    is_static=bool(it.get("is_static", False)),
                    excluded_subtrees=excl,
                ),
            )
        )
    return q


@dataclass
class ScanStats:
    scanned_dirs: int = 0
    cached_items: int = 0
    failed_dirs: int = 0
    failed_dir_paths: list[str] = field(default_factory=list)
    recovered_failed_dirs: int = 0
    resumed_from_checkpoint: bool = False
    resume_partial: bool = False
    visited_total: int = 0
    rate_limited_events: int = 0
    final_rps: float = 0.0
    paused: bool = False
    pending_dirs: int = 0
    aba_skipped_dirs: int = 0
    mtime_pruned_dirs: int = 0
    strm_reason: str = ""
    strm_review_paths: tuple[str, ...] = ()
    cliff_frozen_dirs: int = 0
    cliff_frozen_paths: list[str] = field(default_factory=list)
    protocol_drift_events: int = 0
    covered_roots: tuple[str, ...] = ()
    missing_roots: list[str] = field(default_factory=list)

    @property
    def aba_stale(self) -> bool:
        return self.aba_skipped_dirs > 0


def scan_is_complete(
    stats: ScanStats | None = None,
    refresh_errors: list[str] | tuple[str, ...] | None = None,
    *,
    account_id: int | None = None,
    drive_type: str | None = None,
) -> bool:
    """D-25 统一扫描完整性判据：用于决定是否允许删除 STRM 孤儿，杜绝多处判据分叉。

    刷新错误、断点截断、并发写跳过、断崖冻结、协议漂移或暂停均禁止清理。
    同时检查指定账号的磁盘状态和未完成断点。
    """
    if refresh_errors:
        return False
    if stats is not None and (
        bool(getattr(stats, "resume_partial", False))
        or int(getattr(stats, "failed_dirs", 0) or 0) > 0
        or int(getattr(stats, "aba_skipped_dirs", 0) or 0) > 0
        or int(getattr(stats, "cliff_frozen_dirs", 0) or 0) > 0
        or int(getattr(stats, "protocol_drift_events", 0) or 0) > 0
        or bool(getattr(stats, "paused", False))
    ):
        return False
    if account_id is not None and drive_type:
        st = load_lsdir_scan_state(int(account_id), str(drive_type))
        if isinstance(st, dict):
            status = str(st.get("status") or "").strip().lower()
            if status in ("running", "failed", "paused", "cliff_frozen"):
                return False
            cp = st.get("checkpoint")
            if isinstance(cp, dict):
                if (
                    cp.get("truncated") or cp.get("resume_partial") or (cp.get("pending_queue") or [])
                    or int(cp.get("queue_total") or 0) > 0
                    or bool(cp.get("queue_shards") or cp.get("visited_shards"))
                ):
                    return False
        if str(drive_type).strip().lower() == "115":
            from app.services.drive_account_lsdir_static_state import list_115_flat_checkpoints

            if list_115_flat_checkpoints(int(account_id)):
                return False
    return True


@dataclass
class ScanAccountContext:
    account_id: int
    account_name: str
    drive_type: str
    runtime_config: dict[str, Any]
    runtime_cookie: str
    lsdir_scope: dict[str, Any]


@dataclass(frozen=True)
class TargetPathSpec:
    full_path: str
    recursive: bool
    is_static: bool = False
    excluded_subtrees: tuple[str, ...] = ()


class DirectoryScanError(RuntimeError):
    def __init__(self, fid: str, message: str, *, stats=None):
        self.stats = stats
        super().__init__(message)
        self.fid = str(fid or "")


def _normalize_optional_scan_path(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return _normalize_parent_path(text.replace("\\", "/"))


def _build_static_signature(account_id: int, drive_type: str, static_path: str | None) -> str | None:
    normalized_path = _normalize_optional_scan_path(static_path)
    if not normalized_path:
        return None
    return f"{int(account_id)}:{str(drive_type or '').strip().lower()}:{normalized_path}"


def _build_lsdir_signature(account_id: int, drive_type: str, base_path: str | None) -> str | None:
    normalized_path = _normalize_optional_scan_path(base_path)
    if not normalized_path:
        return None
    return f"{int(account_id)}:{str(drive_type or '').strip().lower()}:{normalized_path}"


def _build_runtime_lsdir_scope(*, account_id: int, drive_type: str, runtime_config: dict[str, Any]) -> dict[str, Any]:
    # P1-4 (M-30): 统一复用 dl302_settings.extract_dl302_lsdir_scan_scope，兑现 v2.45.5 4 盘路径推导（含 default_library_root/default_save_path）
    from types import SimpleNamespace
    import json as _json
    from app.services.dl302_settings import extract_dl302_lsdir_scan_scope

    pseudo_acc = SimpleNamespace(
        id=int(account_id),
        drive_type=str(drive_type or ""),
        config_json=_json.dumps(runtime_config or {}, ensure_ascii=False),
        cookie="",
    )
    derived = extract_dl302_lsdir_scan_scope(pseudo_acc)  # type: ignore[arg-type]
    cache_base_paths = list(derived.get("cache_base_paths") or [])
    cache_base_path = str(derived.get("cache_base_path") or "") or None
    static_cache_base_path = str(derived.get("static_cache_base_path") or "") or None
    from app.services.dl302_settings import extract_dl302_strm_scan_base_paths
    strm_bases = extract_dl302_strm_scan_base_paths(pseudo_acc)
    static_within_cache = bool(derived.get("static_within_cache", False))
    return {
        "cache_base_path": cache_base_path,
        "cache_base_paths": cache_base_paths,
        "strm_base_paths": strm_bases,
        "static_cache_base_path": static_cache_base_path,
        "static_within_cache": static_within_cache,
        "lsdir_signature": _build_lsdir_signature(account_id, drive_type, ",".join(cache_base_paths) if cache_base_paths else None),
        "static_signature": _build_static_signature(account_id, drive_type, static_cache_base_path),
    }


def normalize_targeted_savepath(savepath: str) -> str:
    path = str(savepath or "").strip().replace("\\", "/")
    if not path or "\x00" in path or any(seg in (".", "..") for seg in path.split("/")):
        raise ValueError("无效的定向刷新路径")
    return _normalize_parent_path(path)


def _build_target_paths(savepath: str, relative_dir_paths: list[str] | None, *, recursive_savepath: bool) -> list[tuple[str, bool]]:
    normalized_savepath = normalize_targeted_savepath(savepath)
    target_paths: list[tuple[str, bool]] = [(normalized_savepath, bool(recursive_savepath))]
    seen_paths = {normalized_savepath}
    for raw in relative_dir_paths or []:
        try:
            path = normalize_targeted_savepath(raw)
        except ValueError as exc:
            logger.debug("skip invalid changed directory: %s", exc)
            continue
        full_path = path if is_same_or_child_path(normalized_savepath, path) else _join_full_path(normalized_savepath, path)
        if full_path in seen_paths:
            continue
        seen_paths.add(full_path)
        target_paths.append((full_path, True))
    return target_paths


def _append_cas_root_dir_target_paths(target_paths: list[TargetPathSpec]) -> list[TargetPathSpec]:
    with SessionLocal() as db:
        setting = get_or_create_dl302_setting(db)
        config = load_dl302_config(setting)
    cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    if not cas_root_dir:
        return target_paths
    cas_root_dir = _normalize_parent_path(cas_root_dir)
    if any(item.full_path == cas_root_dir for item in target_paths):
        return target_paths
    target_paths.append(TargetPathSpec(full_path=cas_root_dir, recursive=True))
    return target_paths


def _build_requested_target_specs(
    *,
    savepath: str,
    relative_dir_paths: list[str] | None,
    recursive_savepath: bool,
    lsdir_scope: dict[str, Any],
    allow_static_path_rescan: bool,
    include_static_base: bool,
    include_cas_root_dir: bool,
) -> list[TargetPathSpec]:
    static_base_path = _normalize_optional_scan_path(lsdir_scope.get("static_cache_base_path"))
    raw_targets = _build_target_paths(savepath, relative_dir_paths, recursive_savepath=recursive_savepath)
    target_specs: list[TargetPathSpec] = []

    # 明确指定静态库内的子目录时只刷新该子树，不扩大为整库重扫。
    # 整个静态根及从祖先遍历进入的静态子树仍需显式授权。
    for full_path, recursive in raw_targets:
        normalized_path = _normalize_parent_path(full_path)
        if static_base_path and is_same_or_child_path(parent_path=static_base_path, child_path=normalized_path):
            if not (allow_static_path_rescan or normalized_path != static_base_path or not recursive):
                continue
            target_specs.append(TargetPathSpec(
                full_path=normalized_path, recursive=bool(recursive),
                is_static=bool(normalized_path == static_base_path and recursive),
            ))
            continue
        excluded_subtrees: tuple[str, ...] = ()
        if (
            not allow_static_path_rescan
            and static_base_path
            and is_same_or_child_path(parent_path=normalized_path, child_path=static_base_path)
        ):
            excluded_subtrees = (static_base_path,)
        target_specs.append(TargetPathSpec(
            full_path=normalized_path, recursive=bool(recursive), is_static=False, excluded_subtrees=excluded_subtrees,
        ))

    if include_cas_root_dir:
        target_specs = _append_cas_root_dir_target_paths(target_specs)

    if include_static_base and static_base_path and allow_static_path_rescan:
        target_specs.append(TargetPathSpec(full_path=static_base_path, recursive=True, is_static=True))

    deduped: list[TargetPathSpec] = []
    seen: set[tuple[str, bool]] = set()
    for spec in target_specs:
        key = (spec.full_path, bool(spec.is_static))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(spec)
    return deduped


def trigger_drive_account_lsdir_scan(
    account_id: int,
    source: str,
    *,
    force_empty_overwrite: bool = False,
) -> bool:
    account_key = int(account_id)
    with _running_accounts_lock:
        if account_key in _running_accounts:
            logger.info("drive account lsdir scan skipped: already running account_id=%s source=%s", account_key, source)
            return False
        _running_accounts.add(account_key)

    src_text = str(source or "")
    refresh_status.mark_queued(
        account_key,
        kind=refresh_status.KIND_FULL,
        source=src_text,
    )
    return _submit_lsdir_scan_job(
        account_key,
        name=f"目录全量扫盘（账号 #{account_key}）",
        runner=lambda ctx: _scan_drive_account_worker(
            account_key,
            src_text,
            job_ctx=ctx,
            force_empty_overwrite=bool(force_empty_overwrite),
        ),
    )


_TARGET_FLAGS = (
    "recursive_savepath", "allow_static_path_rescan", "include_static_base",
    "include_cas_root_dir", "force_empty_overwrite", "trigger_strm",
)


def _target_key(item):
    return item.get("savepath"), tuple(sorted(set(item.get("relative_dir_paths") or ())))


def _manual_target(item):
    return item.get("force_empty_overwrite") or item.get("allow_static_path_rescan")


def _enqueue_targeted(account_key: int, job: dict[str, Any], *, skip_if_duplicate: bool) -> str:
    key = _target_key(job)
    with _running_accounts_lock:
        if account_key in _running_accounts:
            queue = _pending_targeted_scans.setdefault(account_key, [])
            active = _active_targeted.get(account_key)
            if (active and not active.get("trigger_strm", True) and job["trigger_strm"]
                    and (is_same_or_child_path(active["savepath"], job["savepath"])
                         or is_same_or_child_path(job["savepath"], active["savepath"]))):
                # 后到请求自己的目标范围需要补写，即便前一轮已把变化写进缓存。
                job["include_existing"] = True
            for existing in queue:
                if _target_key(existing) == key:
                    for flag in _TARGET_FLAGS:
                        existing[flag] = bool(existing.get(flag, flag == "trigger_strm") or job[flag])
                    existing["include_existing"] = bool(existing.get("include_existing") or job.get("include_existing"))
                    logger.info("lsdir merged account_id=%s path=%s pending=%s", account_key, key[0], len(queue))
                    return "merged"
            if skip_if_duplicate and active and _target_key(active) == key and all(
                not job[flag] or active.get(flag, flag == "trigger_strm") for flag in _TARGET_FLAGS
            ):
                return "duplicate"
            if len(queue) >= 16:
                victim = next((item for item in reversed(queue) if not _manual_target(item)), None)
                if not _manual_target(job) or victim is None:
                    logger.warning("lsdir queue full, dropped account_id=%s source=%s path=%s pending=%s",
                                   account_key, job["source"], key[0], len(queue))
                    return "queue_full"
                queue.remove(victim)
                logger.warning("lsdir manual scan evicted background item account_id=%s path=%s",
                               account_key, victim["savepath"])
            queue.append(job)
            refresh_status.set_targeted_queue_depth(account_key, len(queue))
            return "queued"
        _running_accounts.add(account_key)
        _active_targeted[account_key] = job
    return "queued" if _submit_targeted_job(account_key, job) else "cancelled"


def trigger_drive_account_lsdir_targeted_scan(
    account_id: int,
    *,
    savepath: str,
    relative_dir_paths: list[str] | None,
    source: str,
    recursive_savepath: bool = False,
    allow_static_path_rescan: bool = False,
    include_static_base: bool = False,
    include_cas_root_dir: bool = False,
    force_empty_overwrite: bool = False,
    trigger_strm: bool = True,
    status_kind: str = "",
    skip_if_duplicate: bool = False,
    outcome: dict | None = None,
) -> bool:
    result = _enqueue_targeted(int(account_id), {
        "savepath": normalize_targeted_savepath(savepath),
        "relative_dir_paths": [str(item or "") for item in (relative_dir_paths or [])],
        "source": str(source or ""),
        "recursive_savepath": bool(recursive_savepath),
        "allow_static_path_rescan": bool(allow_static_path_rescan),
        "include_static_base": bool(include_static_base),
        "include_cas_root_dir": bool(include_cas_root_dir),
        "force_empty_overwrite": bool(force_empty_overwrite),
        "trigger_strm": bool(trigger_strm),
        "status_kind": str(status_kind or refresh_status.KIND_TARGETED),
    }, skip_if_duplicate=skip_if_duplicate)
    if outcome is not None:
        outcome["reason"] = result
    return result in ("queued", "merged")


_CLEAR_BATCH_SIZE = 2000


def _chunked_clear_account_lsdir_cache(account_key: int) -> int:
    """Release the SQLite writer between batches and stop if roots are restored."""
    from app.services.write_gate import run_in_write_gate

    cache = DriveAccountLsdirCache
    target = cache.account_id == account_key
    total = 0
    # PATCH writes its refresh log after submitting this job. Give it the first write slot.
    time.sleep(0.05)
    with SessionLocal() as db:
        def clear_chunk() -> int:
            ids = db.scalars(select(cache.id).where(target).limit(_CLEAR_BATCH_SIZE)).all()
            if not ids:
                return 0
            account = db.get(DriveAccount, account_key, populate_existing=True)
            if account and (
                extract_dl302_cache_base_paths(account)
                or extract_dl302_strm_scan_base_paths(account)
                or extract_dl302_static_cache_base_path(account)
            ):
                return 0
            result = db.execute(delete(cache).where(target, cache.id.in_(ids)))
            db.commit()
            return result.rowcount

        while deleted := run_in_write_gate(
            db, clear_chunk, task=f"lsdir_clear:{account_key}", module="lsdir_cache",
            action="clear_chunk", register_heartbeat=False,
        ):
            total += deleted
            time.sleep(0.01)  # Let other SQLite writers run between commits.
    return total


def rebuild_drive_account_lsdir_cache_for_current_302_path(
    account_id: int,
    source: str,
    old_base_path: str | None = None,
    *,
    old_base_paths: list[str] | None = None,
    old_static_base_path: str | None = None,
    rebuild_dynamic: bool = True,
    rebuild_static: bool = False,
    rescan_static: bool = False,
    force_empty_overwrite: bool = False,
) -> dict[str, Any]:
    account_key = int(account_id)
    cleared = 0
    static_cleared = 0
    with SessionLocal() as db:
        account = db.get(DriveAccount, account_key)
        if account is None:
            return {
                "account_id": account_key,
                "cleared": 0,
                "queued": False,
                "base_path": None,
                "base_paths": [],
                "reason": "account_not_found",
                "static_requested": bool(rescan_static or rebuild_static),
                "static_queued": False,
                "static_skipped_reason": "account_not_found",
            }
        base_paths = extract_dl302_cache_base_paths(account) or extract_dl302_strm_scan_base_paths(account)
        base_path = base_paths[0] if base_paths else None
        static_base_path = extract_dl302_static_cache_base_path(account)
        static_cache_empty = False
        if static_base_path:
            static_freshness = get_drive_account_lsdir_cache_subtree_freshness(
                db,
                account_id=account_key,
                full_path=static_base_path,
            )
            static_cache_empty = int(static_freshness.get("total") or 0) == 0
        prev_paths = (
            normalize_account_posix_paths(old_base_paths)
            if old_base_paths is not None
            else (normalize_account_posix_paths(old_base_path) if old_base_path else [])
        )
        roots_changed = bool(prev_paths) and prev_paths != base_paths
        no_roots = not base_paths and not static_base_path
        defer_clear = no_roots and os.getenv("XXM_TESTING") != "1" and db.scalar(
            select(DriveAccountLsdirCache.id).where(DriveAccountLsdirCache.account_id == account_key)
            .offset(_CLEAR_BATCH_SIZE).limit(1)
        ) is not None

        # F-110 死线③：同步根目录变更或被清空时，必须全量清理该账号缓存，禁止新旧根目录混用
        if roots_changed or no_roots:
            if not defer_clear:
                cleared = delete_drive_account_lsdir_cache_by_account(db, account_key)
            clear_lsdir_scan_state(account_key, str(account.drive_type or ""))
            if no_roots:
                clear_static_scan_state(account_key, str(account.drive_type or ""))
            logger.info(
                "drive account lsdir full clear on root change account_id=%s source=%s old_paths=%s new_paths=%s cleared=%s",
                account_key,
                source,
                prev_paths,
                base_paths,
                cleared,
            )
        if old_static_base_path and old_static_base_path != static_base_path and not no_roots:
            static_cleared += delete_drive_account_lsdir_cache_subtree_by_path(
                db,
                account_id=account_key,
                full_path=old_static_base_path,
            )
            clear_static_scan_state(account_key, str(account.drive_type or ""))
        if rebuild_static and static_base_path:
            clear_static_scan_state(account_key, str(account.drive_type or ""))
        if rebuild_dynamic and base_paths:
            clear_lsdir_scan_state(account_key, str(account.drive_type or ""))
        from app.services.write_gate import run_in_write_gate

        run_in_write_gate(
            db,
            db.commit,
            task=f"lsdir_rebuild:{account_key}",
            module="lsdir_cache",
            action="rebuild_prepare",
            budget_s=8.0,
            register_heartbeat=False,
        )

    if no_roots:
        if defer_clear:
            from app.services.background_jobs import background_job_manager

            background_job_manager.submit(
                "drive_lsdir_clear", lambda _ctx: _chunked_clear_account_lsdir_cache(account_key),
                name=f"清理网盘目录缓存 #{account_key}", dedup_key=str(account_key),
            )
        logger.info(
            "drive account lsdir rebuild skipped: missing cache_path account_id=%s source=%s cleared=%s deferred=%s",
            account_key,
            source,
            cleared,
            defer_clear,
        )
        return {
            "account_id": account_key,
            "cleared": int((cleared or 0) + (static_cleared or 0)),
            "queued": False,
            "base_path": None,
            "base_paths": [],
            "reason": "missing_302_path",
            "static_requested": bool(rescan_static or rebuild_static),
            "static_queued": False,
            "static_skipped_reason": "missing_static_path" if bool(rescan_static or rebuild_static) else None,
        }

    request_static = bool(rescan_static or rebuild_static)
    effective_allow_static = bool(request_static or static_cache_empty)
    queued = False
    if rebuild_dynamic and len(base_paths) > 1:
        # 多根目录统一走全量扫描入口，覆盖账号全部同步根目录
        queued = trigger_drive_account_lsdir_scan(
            account_key,
            source=source,
            force_empty_overwrite=bool(force_empty_overwrite),
        )
    elif rebuild_dynamic and (base_path or static_base_path):
        queued = trigger_drive_account_lsdir_targeted_scan(
            account_key,
            savepath=base_path or static_base_path or "/",
            relative_dir_paths=None,
            recursive_savepath=True,
            source=source,
            allow_static_path_rescan=effective_allow_static,
            include_static_base=effective_allow_static,
            force_empty_overwrite=bool(force_empty_overwrite),
        )
    elif effective_allow_static and static_base_path:
        queued = trigger_drive_account_lsdir_targeted_scan(
            account_key,
            savepath=static_base_path,
            relative_dir_paths=None,
            recursive_savepath=True,
            source=source,
            allow_static_path_rescan=True,
            include_static_base=False,
            force_empty_overwrite=bool(force_empty_overwrite),
        )
    reason = "queued" if queued else "running"
    logger.info(
        "drive account lsdir rebuild requested account_id=%s source=%s cleared=%s static_cleared=%s queued=%s base_paths=%s static_path=%s request_static=%s reason=%s",
        account_key,
        source,
        cleared,
        static_cleared,
        queued,
        base_paths,
        static_base_path,
        request_static,
        reason,
    )
    return {
        "account_id": account_key,
        "cleared": int((cleared or 0) + (static_cleared or 0)),
        "queued": bool(queued),
        "base_path": str(base_path or static_base_path),
        "base_paths": base_paths,
        "reason": reason,
        "static_requested": request_static,
        "static_queued": bool(queued and request_static and static_base_path),
        "static_skipped_reason": None if (request_static and static_base_path) else ("missing_static_path" if request_static else None),
    }


class DriveAccountLsdirScanBusyError(RuntimeError):
    """v2.24 R2-144: 网盘目录缓存扫描互斥占用/等待超时异常（携带 account_id / pending_dirs / waited 上下文）。"""

    def __init__(
        self,
        *,
        account_id: int,
        savepath: str,
        pending_dirs: int = 0,
        waited: float = 0.0,
    ) -> None:
        self.account_id = int(account_id)
        self.savepath = str(savepath or "/")
        self.pending_dirs = max(0, int(pending_dirs or 0))
        self.waited = round(max(0.0, float(waited or 0.0)), 1)
        if self.waited > 0:
            msg = (
                f"网盘目录缓存扫描进行中，等待锁超时"
                f"（account_id={self.account_id}，savepath={self.savepath}，"
                f"pending_dirs={self.pending_dirs}，已等待={self.waited:.1f}s）"
            )
        else:
            msg = (
                f"网盘目录缓存扫描进行中"
                f"（account_id={self.account_id}，savepath={self.savepath}，"
                f"pending_dirs={self.pending_dirs}）"
            )
        super().__init__(msg)


_VERIFY_PARENT_SOURCES = {"sync_executor:delete_source", "monitor_organize.post_strm"}


def refresh_drive_account_lsdir_paths(
    account_id: int,
    *,
    savepath: str,
    relative_dir_paths: list[str] | None,
    source: str,
    recursive_savepath: bool = False,
    wait_if_busy: bool = False,
    max_wait_seconds: float = 30.0,
    progress_hook=None,
    include_cas_root_dir: bool = False,
    allow_static_path_rescan: bool = False,
    include_static_base: bool = False,
    status_kind: str = "",
    trigger_strm: bool = True,
    collect_strm_ops: list | None = None,
    request_interval_sec: float | None = None,
    cancel_event: threading.Event | None = None,
    force_empty_overwrite: bool = False,
) -> ScanStats:
    account_key = int(account_id)
    normalized_savepath = normalize_targeted_savepath(savepath)
    status_kind_text = str(status_kind or refresh_status.KIND_TARGETED)
    refresh_status.mark_queued(
        account_key,
        kind=status_kind_text,
        source=str(source or ""),
        savepath=normalized_savepath,
        target_dirs=len(relative_dir_paths or []),
        dedup_key=refresh_status.build_dedup_key(
            kind=status_kind_text, savepath=normalized_savepath,
            relative_dirs=[str(item or "") for item in (relative_dir_paths or [])],
        ),
    )

    waited = 0.0
    while True:
        with _running_accounts_lock:
            if account_key not in _running_accounts:
                _running_accounts.add(account_key)
                _active_targeted[account_key] = {
                    "savepath": normalized_savepath, "relative_dir_paths": relative_dir_paths,
                    "trigger_strm": trigger_strm, "recursive_savepath": recursive_savepath,
                }
                break
        if not bool(wait_if_busy):
            cur_pending = int((refresh_status.get_status(account_key) or {}).get("pending_dirs") or 0)
            refresh_status.abandon_queued(account_key, error="scan_busy")
            raise DriveAccountLsdirScanBusyError(
                account_id=account_key,
                savepath=normalized_savepath,
                pending_dirs=cur_pending,
                waited=0.0,
            )
        refresh_status.mark_waiting(account_key)
        if waited >= float(max_wait_seconds or 0):
            cur_pending = int((refresh_status.get_status(account_key) or {}).get("pending_dirs") or 0)
            refresh_status.abandon_queued(account_key, error=f"scan_busy_timeout waited={waited:.1f}s")
            raise DriveAccountLsdirScanBusyError(
                account_id=account_key,
                savepath=normalized_savepath,
                pending_dirs=cur_pending,
                waited=waited,
            )
        time.sleep(0.2)
        waited += 0.2

    started_at = time.monotonic()
    failed_fid: str | None = None
    stats = ScanStats()
    scan_error: str = ""
    ops = []
    target_specs: list[TargetPathSpec] = []
    context = None
    try:
        context = _load_scan_account_context(account_id=account_key, source=source, scan_label="sync targeted scan")
        if context is None:
            raise RuntimeError(f"drive account unavailable account_id={account_key}")
        refresh_status.mark_running(
            account_key,
            drive_type=context.drive_type,
            kind=status_kind_text,
            source=str(source or ""),
            savepath=normalized_savepath,
        )
        adapter = AdapterFactory.create_adapter(
            context.drive_type,
            context.runtime_cookie,
            config=context.runtime_config,
            account_name=context.account_name,
        )
        if adapter is None:
            raise RuntimeError(f"drive account adapter unavailable account_id={account_key} drive_type={context.drive_type}")
        if not getattr(adapter, "is_active", False):
            ok = adapter.init()
            if not ok:
                raise RuntimeError(f"drive account adapter init failed account_id={account_key} drive_type={context.drive_type}")
        target_specs = _build_requested_target_specs(
            savepath=normalized_savepath,
            relative_dir_paths=relative_dir_paths,
            recursive_savepath=recursive_savepath,
            lsdir_scope=context.lsdir_scope,
            allow_static_path_rescan=allow_static_path_rescan,
            include_static_base=include_static_base,
            include_cas_root_dir=include_cas_root_dir,
        )
        clear_account_scan_pause(account_key)
        before = targeted_strm.snapshot(account_key, target_specs) if trigger_strm or collect_strm_ops is not None else None
        stats = _refresh_account_paths(
            account_id=context.account_id,
            drive_type=context.drive_type,
            adapter=adapter,
            target_paths=target_specs,
            lsdir_scope=dict(context.lsdir_scope, targeted=True, verify_deleted_parent=source in _VERIFY_PARENT_SOURCES),
            progress_hook=_build_refresh_progress_hook(account_key, progress_hook),
            request_interval_sec=request_interval_sec,
            cancel_event=cancel_event,
            account_name=context.account_name,
            prune_unchanged_dirs=not bool(allow_static_path_rescan) and source != "strm_sync.full",
            force_empty_overwrite=bool(force_empty_overwrite),
        )
        ops = _scan_strm_changes(context, target_specs, before, stats, include_existing=collect_strm_ops is not None)

        def _post_scan_commit() -> None:
            # R2-65: 只在短事务里落运行日志并立刻提交，绝不在同一写事务内执行 18-27s 的 STRM 重建
            with SessionLocal() as db:
                try:
                    try:
                        from app.services import operation_logs

                        log_status = "partial" if not scan_is_complete(stats) else ("success" if stats.scanned_dirs else "skipped")
                        summary_text = (
                            f"目录缓存刷新已安全暂停（已保留断点）：{normalized_savepath}（已扫 {stats.scanned_dirs} 目录，待续扫 {stats.pending_dirs} 目录，条目 {stats.cached_items}）"
                            if stats.paused
                            else f"目录缓存刷新：{normalized_savepath}（目录 {stats.scanned_dirs}，条目 {stats.cached_items}）"
                        )
                        if getattr(stats, "strm_reason", "") == "output_cliff":
                            log_status = "partial"
                            summary_text += "，STRM 输出骤降，已禁止删除，请复核目录"
                        operation_logs.write_operation_log(
                            db,
                            module="lsdir_cache",
                            action="refresh_paths",
                            status=log_status,
                            trigger=str(source or "scan")[:64],
                            target_type="drive_account",
                            target_id=str(context.account_id),
                            target_name=context.account_name,
                            summary=summary_text,
                            duration_ms=int((time.monotonic() - started_at) * 1000),
                        )
                    except Exception:
                        logger.warning("写入 lsdir_cache 成功运行日志失败", exc_info=True)
                    db.commit()
                except Exception:
                    db.rollback()
                    raise

        _with_lock_retry(_post_scan_commit)
    except Exception as exc:
        failed_fid = getattr(exc, "fid", None) or failed_fid
        scan_error = str(exc).strip() or type(exc).__name__
        logger.exception(
            "drive account lsdir sync targeted scan failed account_id=%s source=%s failed_fid=%s target_paths=%s",
            account_key,
            source,
            failed_fid,
            [item.full_path for item in target_specs],
        )
        # F-037 / 附录 B.3: 失败的 lsdir 定向刷新必须落库到 operation_logs，避免排障不可见
        try:
            def _write_fail_oplog() -> None:
                with SessionLocal() as err_db:
                    try:
                        from app.services import operation_logs

                        operation_logs.write_operation_log(
                            err_db,
                            module="lsdir_cache",
                            action="refresh_paths",
                            status="failed",
                            trigger=str(source or "scan")[:64],
                            target_type="drive_account",
                            target_id=str(account_key),
                            target_name=getattr(context, "account_name", None) if "context" in locals() and context else None,
                            summary=f"目录缓存刷新失败：{normalized_savepath}",
                            error_message=scan_error[:2000],
                            duration_ms=int((time.monotonic() - started_at) * 1000),
                        )
                        err_db.commit()
                    except Exception:
                        err_db.rollback()
                        raise

            _with_lock_retry(_write_fail_oplog)
        except Exception:
            logger.warning("写入 lsdir_cache 失败运行日志异常 account_id=%s", account_key, exc_info=True)
        raise
    finally:
        with _release_and_drain(account_key):
            _finalize_refresh_status(account_key, stats=stats, error=scan_error, started_at=started_at)
            if not scan_error and trigger_strm:
                targeted_strm.dispatch(account_key, target_specs, ops, f"{source}.sync_targeted")
        logger.info(
            "drive account lsdir sync targeted scan finished account_id=%s source=%s scanned_dirs=%s cached_items=%s duration_ms=%s failed_fid=%s target_paths=%s",
            account_key,
            source,
            stats.scanned_dirs,
            stats.cached_items,
            int((time.monotonic() - started_at) * 1000),
            failed_fid or "", [item.full_path for item in target_specs],
        )

    if collect_strm_ops is not None:
        collect_strm_ops.extend(ops)
    return stats


def _large_strm_scan(stats):
    stats.strm_reason = "streaming_rebuild"
    return targeted_strm.Changes(reason=stats.strm_reason)


def _scan_strm_changes(context, targets, before, stats, *, include_existing=False):
    if before is None or stats.paused or (not stats.scanned_dirs and not include_existing):
        return []
    if before is targeted_strm.LARGE or getattr(stats, "cached_items", 0) >= targeted_strm.SNAPSHOT_LIMIT:
        return _large_strm_scan(stats)
    after = targeted_strm.snapshot(context.account_id, targets)
    changes = targeted_strm.changes(
        before, after, account_id=context.account_id, targets=targets,
        complete=scan_is_complete(stats, account_id=context.account_id, drive_type=context.drive_type),
        include_existing=include_existing,
    )
    stats.strm_reason = changes.reason
    stats.strm_review_paths = changes.review_paths
    return changes


def trigger_drive_account_lsdir_refresh_async(
    account_id: int,
    *,
    savepath: str,
    relative_dir_paths: list[str] | None,
    source: str,
    recursive_savepath: bool = False,
    max_wait_seconds: float = 600.0,
    include_cas_root_dir: bool = False,
    status_kind: str = "",
    skip_if_duplicate: bool = False,
    trigger_strm: bool = True,
    allow_static_path_rescan: bool = False,
    include_static_base: bool = False,
    force_empty_overwrite: bool = False,
    outcome: dict | None = None,
) -> bool:
    """兼容异步入口。已提交或合并返回 True，队满或跳过执行中重复项返回 False。"""
    return trigger_drive_account_lsdir_targeted_scan(
        account_id, savepath=savepath, relative_dir_paths=relative_dir_paths, source=source,
        recursive_savepath=recursive_savepath, include_cas_root_dir=include_cas_root_dir,
        status_kind=status_kind, skip_if_duplicate=skip_if_duplicate, trigger_strm=trigger_strm, outcome=outcome,
        allow_static_path_rescan=allow_static_path_rescan, include_static_base=include_static_base,
        force_empty_overwrite=force_empty_overwrite,
    )


def recover_incomplete_drive_account_static_scans(source: str = "startup.recover_static_lsdir") -> dict[str, int]:
    with SessionLocal() as db:
        accounts = (
            db.query(DriveAccount)
            .filter(
                DriveAccount.enabled.is_(True),
                DriveAccount.runtime_status == "active",
            )
            .order_by(DriveAccount.id.asc())
            .all()
        )

    checked = 0
    queued = 0
    skipped = 0
    for account in accounts:
        static_base_path = extract_dl302_static_cache_base_path(account)
        if not static_base_path:
            continue
        checked += 1
        if not should_rescan_static_path(
            int(account.id),
            str(account.drive_type or ""),
            static_path=static_base_path,
            signature=_build_static_signature(int(account.id), str(account.drive_type or ""), static_base_path),
        ):
            skipped += 1
            continue
        ok = trigger_drive_account_lsdir_targeted_scan(
            int(account.id),
            savepath=static_base_path,
            relative_dir_paths=None,
            source=source,
            recursive_savepath=True,
            allow_static_path_rescan=True,
            include_static_base=False,
        )
        if ok:
            queued += 1
        else:
            skipped += 1
    logger.info(
        "drive account static lsdir recovery finished checked=%s queued=%s skipped=%s",
        checked,
        queued,
        skipped,
    )
    return {"checked": checked, "queued": queued, "skipped": skipped}


def recover_incomplete_drive_account_lsdir_scans(source: str = "startup.recover_lsdir") -> dict[str, int]:
    with SessionLocal() as db:
        accounts = (
            db.query(DriveAccount)
            .filter(
                DriveAccount.enabled.is_(True),
                DriveAccount.runtime_status == "active",
            )
            .order_by(DriveAccount.id.asc())
            .all()
        )

    checked = 0
    queued = 0
    skipped = 0
    for account in accounts:
        base_path = (
            extract_dl302_cache_base_path(account)
            or extract_dl302_strm_scan_base_path(account)
            or extract_dl302_static_cache_base_path(account)
        )
        if not base_path:
            continue
        static_base_path = extract_dl302_static_cache_base_path(account)
        checked += 1
        state = load_lsdir_scan_state(int(account.id), str(account.drive_type or ""))
        with SessionLocal() as db:
            freshness = get_drive_account_lsdir_cache_subtree_freshness(db, account_id=int(account.id), full_path=base_path)
            static_total = (
                int(
                    get_drive_account_lsdir_cache_subtree_freshness(
                        db, account_id=int(account.id), full_path=static_base_path
                    ).get("total")
                    or 0
                )
                if static_base_path
                else 0
            )
        total = int(freshness.get("total") or 0)
        if state is None and total > 0 and scan_is_complete(account_id=account.id, drive_type=account.drive_type):
            mark_lsdir_scan_completed(
                int(account.id),
                str(account.drive_type or ""),
                base_path=base_path,
                signature=_build_lsdir_signature(int(account.id), str(account.drive_type or ""), base_path),
            )
            skipped += 1
            continue
        # 若目录缓存为空（首次部署或曾因 static_lsdir_cache_path==lsdir_cache_path 导致空扫），强制执行首次完整扫描
        need_initial_static_scan = bool(total == 0 or (static_base_path and static_total == 0))
        if not need_initial_static_scan and not should_rescan_lsdir_path(
            int(account.id),
            str(account.drive_type or ""),
            base_path=base_path,
            signature=_build_lsdir_signature(int(account.id), str(account.drive_type or ""), base_path),
        ):
            skipped += 1
            continue
        ok = trigger_drive_account_lsdir_targeted_scan(
            int(account.id),
            savepath=base_path,
            relative_dir_paths=None,
            source=source,
            recursive_savepath=True,
            allow_static_path_rescan=need_initial_static_scan,
            include_static_base=bool(static_base_path and static_total == 0),
        )
        if ok:
            queued += 1
        else:
            skipped += 1
    logger.info(
        "drive account lsdir recovery finished checked=%s queued=%s skipped=%s",
        checked,
        queued,
        skipped,
    )
    return {"checked": checked, "queued": queued, "skipped": skipped}


def _build_refresh_progress_hook(account_id: int, delegate=None, *, hb: Any = None):
    """把扫描进度同步到刷新状态登记表与全站心跳中心，同时兼容 1 参 dict（扁平/高速扫盘）与 3 参 (ScanStats, path, queue_len)。"""

    def _hook(*args: Any) -> None:
        from types import SimpleNamespace

        stats_obj: Any = None
        if len(args) == 1 and isinstance(args[0], dict):
            payload = args[0]
            scanned = int(payload.get("scanned_dirs") or 0)
            cached = int(payload.get("cached_items") or 0)
            pending = int(payload.get("pending_dirs") or 0)
            current_path = str(payload.get("current_path") or "")
            stats_obj = SimpleNamespace(scanned_dirs=scanned, cached_items=cached)
        elif len(args) >= 3:
            stats_obj, raw_path, raw_queue = args[0], args[1], args[2]
            if isinstance(stats_obj, dict):
                scanned = int(stats_obj.get("scanned_dirs") or 0)
                cached = int(stats_obj.get("cached_items") or 0)
            else:
                scanned = int(getattr(stats_obj, "scanned_dirs", 0) or 0)
                cached = int(getattr(stats_obj, "cached_items", 0) or 0)
            current_path = str(raw_path or "")
            try:
                pending = int(raw_queue or 0)
            except (TypeError, ValueError):
                pending = 0
        else:
            return
        refresh_status.update_progress(
            int(account_id),
            scanned_dirs=scanned,
            cached_items=cached,
            current_path=current_path,
            pending_dirs=pending,
        )
        if hb is not None:
            hb.beat(
                stage="scanning",
                progress=f"已扫 {scanned} 目录 / {cached} 条：{current_path[:80] or '/'}",
                done=scanned,
                total=scanned + pending,
            )
        if delegate is not None:
            try:
                delegate(stats_obj, current_path, pending)
            except TypeError:
                delegate(
                    {
                        "scanned_dirs": scanned,
                        "cached_items": cached,
                        "pending_dirs": pending,
                        "current_path": current_path,
                    }
                )

    return _hook


def _finalize_refresh_status(account_id: int, *, stats: ScanStats, error: str, started_at: float) -> None:
    """统一收尾：无论成功/失败/提前 return，状态都不会残留在 running。"""
    duration_ms = int((time.monotonic() - float(started_at)) * 1000)
    scanned_dirs = int(getattr(stats, "scanned_dirs", 0) or 0)
    cached_items = int(getattr(stats, "cached_items", 0) or 0)
    if not error and getattr(stats, "strm_reason", "") == "output_cliff":
        error = "output_cliff：STRM 输出骤降，已禁止删除，请复核扫描目录"
    if str(error or "").strip():
        refresh_status.mark_failed(
            int(account_id),
            error=str(error),
            scanned_dirs=scanned_dirs,
            cached_items=cached_items,
            duration_ms=duration_ms,
        )
        return
    if bool(getattr(stats, "paused", False)):
        refresh_status.mark_paused(
            int(account_id),
            scanned_dirs=scanned_dirs,
            cached_items=cached_items,
            pending_dirs=int(getattr(stats, "pending_dirs", 0) or 0),
            duration_ms=duration_ms,
        )
        return
    cliff_cnt = int(getattr(stats, "cliff_frozen_dirs", 0) or 0)
    aba_count = int(getattr(stats, "aba_skipped_dirs", 0) or 0)
    if cliff_cnt > 0 or aba_count:
        refresh_status.mark_failed(
            int(account_id),
            error=(
                f"触发归零断崖保护（{cliff_cnt} 个原非空目录突变为 0 项，已冻结清空防误删）"
                if cliff_cnt else f"扫描时有 {aba_count} 个目录发生变动，已保留原缓存并安排补扫"
            ),
            scanned_dirs=scanned_dirs,
            cached_items=cached_items,
            duration_ms=duration_ms,
        )
        return
    refresh_status.mark_completed(
        int(account_id),
        scanned_dirs=scanned_dirs,
        cached_items=cached_items,
        duration_ms=duration_ms,
    )


def _prepare_scan_adapter(context: ScanAccountContext, source: str) -> tuple[Any, str]:
    adapter = AdapterFactory.create_adapter(
        context.drive_type, context.runtime_cookie, config=context.runtime_config, account_name=context.account_name,
    )
    if adapter is None:
        error = "adapter_unavailable"
    elif not getattr(adapter, "is_active", False) and not adapter.init():
        error = "adapter_init_failed"
    else:
        return adapter, ""
    logger.warning("drive account lsdir scan aborted: %s account_id=%s account_name=%s drive_type=%s source=%s",
                   error, context.account_id, context.account_name, context.drive_type, source)
    return None, error


def _scan_drive_account_worker(
    account_id: int,
    source: str,
    *,
    job_ctx: Any = None,
    force_empty_overwrite: bool = False,
) -> None:
    started_at = time.monotonic()
    failed_fid: str | None = None
    stats = ScanStats()
    scan_error: str = ""
    target_specs: list[TargetPathSpec] = []
    prune = False
    cancel_ev = getattr(job_ctx, "cancel_event", None)
    try:
        with _acquire_global_scan_slot(account_id, source):
            context = _load_scan_account_context(account_id=account_id, source=source, scan_label="scan")
            if context is None:
                scan_error = "account_unavailable"
                return
            refresh_status.mark_running(
                int(account_id), consume_pending=False,
                drive_type=context.drive_type,
                kind=refresh_status.KIND_FULL,
                source=str(source or ""),
                savepath=str(context.lsdir_scope.get("cache_base_path") or ""),
            )
            adapter, scan_error = _prepare_scan_adapter(context, source)
            if scan_error:
                return
            clear_account_scan_pause(int(account_id))
            from contextlib import nullcontext
            from app.services import task_heartbeat

            hb_ctx = (
                nullcontext(job_ctx.heartbeat)
                if job_ctx is not None and getattr(job_ctx, "heartbeat", None) is not None
                else task_heartbeat.start_task(
                    f"drive_lsdir_scan:full:{context.account_id}",
                    kind="drive_lsdir_scan",
                    module="drive_lsdir_scan",
                    action="full_scan",
                    name=f"目录全量刷新（{context.account_name}）",
                    stage="scanning",
                    progress="开始全量扫描目录树...",
                    timeout_seconds=86400.0,
                )
            )
            with hb_ctx as hb_full:
                if job_ctx is not None:
                    job_ctx.update(stage="scanning", message=f"全量扫描 {context.account_name}")
                stats = _walk_account_tree(
                    account_id=context.account_id,
                    account_name=context.account_name,
                    drive_type=context.drive_type,
                    adapter=adapter,
                    lsdir_scope=context.lsdir_scope,
                    progress_hook=_build_refresh_progress_hook(int(account_id), hb=hb_full),
                    cancel_event=cancel_ev,
                    force_empty_overwrite=bool(force_empty_overwrite),
                )
                prune = scan_is_complete(stats, account_id=context.account_id, drive_type=context.drive_type)
    except Exception as exc:
        failed_fid = getattr(exc, "fid", None) or failed_fid
        scan_error = str(exc).strip() or type(exc).__name__
        logger.exception(
            "drive account lsdir scan failed account_id=%s source=%s failed_fid=%s",
            account_id,
            source,
            failed_fid,
        )
    finally:
        if job_ctx is not None:
            cliff_cnt = int(getattr(stats, "cliff_frozen_dirs", 0) or 0)
            if cancel_ev is not None and cancel_ev.is_set():
                job_status = "cancelled"
                job_stage = "cancelled"
                job_msg = "扫描已取消"
            elif scan_error:
                job_status = "failed"
                job_stage = "failed"
                job_msg = scan_error
            elif cliff_cnt > 0:
                job_status = "partial"
                job_stage = "cliff_frozen"
                job_msg = f"触发归零断崖保护（{cliff_cnt} 个原非空目录已冻结清空，共扫描 {stats.scanned_dirs} 目录）"
            elif not scan_is_complete(stats):
                job_status = "partial"
                job_stage = "aba_stale" if stats.aba_stale else "incomplete"
                job_msg = f"扫描未完成，失败 {stats.failed_dirs}，并发变动 {stats.aba_skipped_dirs}"
            else:
                job_status = "completed"
                job_stage = "done"
                job_msg = f"扫描 {stats.scanned_dirs} 目录 / {stats.cached_items} 条目"
            job_ctx.finish(
                status=job_status,
                stage=job_stage,
                message=job_msg,
                error=scan_error or (job_msg if cliff_cnt > 0 else None),
            )
        with _release_and_drain(int(account_id)):
            _finalize_refresh_status(int(account_id), stats=stats, error=scan_error, started_at=started_at)
            if not scan_error and not stats.paused:
                _schedule_full_scan_strm(source=f"{source}.full", prune_orphans=prune)
        logger.info(
            "drive account lsdir scan finished account_id=%s source=%s scanned_dirs=%s cached_items=%s duration_ms=%s failed_fid=%s",
            account_id,
            source,
            stats.scanned_dirs,
            stats.cached_items,
            int((time.monotonic() - started_at) * 1000),
            failed_fid or "",
        )


def _scan_drive_account_targeted_worker(
    account_id: int,
    source: str,
    savepath: str,
    relative_dir_paths: list[str] | None,
    recursive_savepath: bool,
    allow_static_path_rescan: bool,
    include_static_base: bool,
    *,
    include_cas_root_dir: bool = False,
    status_kind: str = "",
    job_ctx: Any = None,
    force_empty_overwrite: bool = False,
    trigger_strm: bool = True,
    include_existing: bool = False,
) -> None:
    started_at = time.monotonic()
    failed_fid: str | None = None
    stats = ScanStats()
    target_specs: list[TargetPathSpec] = []
    ops = []
    scan_error: str = ""
    cancel_ev = getattr(job_ctx, "cancel_event", None)
    eff_kind = str(status_kind or refresh_status.KIND_TARGETED)
    try:
        with _acquire_global_scan_slot(account_id, source):
            context = _load_scan_account_context(account_id=account_id, source=source, scan_label="targeted scan")
            if context is None:
                scan_error = "account_unavailable"
                return
            refresh_status.mark_running(
                int(account_id), consume_pending=False,
                drive_type=context.drive_type,
                kind=eff_kind,
                source=str(source or ""),
                savepath=str(savepath or ""),
            )
            adapter, scan_error = _prepare_scan_adapter(context, source)
            if scan_error:
                return
            target_specs = _build_requested_target_specs(
                savepath=savepath,
                relative_dir_paths=relative_dir_paths,
                recursive_savepath=recursive_savepath,
                lsdir_scope=context.lsdir_scope,
                allow_static_path_rescan=allow_static_path_rescan,
                include_static_base=include_static_base,
                include_cas_root_dir=bool(include_cas_root_dir),
            )
            if not target_specs and not allow_static_path_rescan:
                # 兜底：若目标路径因与 static_lsdir_cache_path 重叠被全部过滤，且该路径当前缓存条目为 0，自动放行首次扫描
                static_base = _normalize_optional_scan_path(context.lsdir_scope.get("static_cache_base_path"))
                if static_base:
                    with SessionLocal() as check_db:
                        freshness = get_drive_account_lsdir_cache_subtree_freshness(
                            check_db, account_id=context.account_id, full_path=static_base
                        )
                        st_total = int(freshness.get("total") or 0)
                    if st_total == 0:
                        logger.info(
                            "drive account lsdir targeted scan auto-enabled initial static scan account_id=%s source=%s static_path=%s",
                            account_id,
                            source,
                            static_base,
                        )
                        target_specs = _build_requested_target_specs(
                            savepath=savepath,
                            relative_dir_paths=relative_dir_paths,
                            recursive_savepath=recursive_savepath,
                            lsdir_scope=context.lsdir_scope,
                            allow_static_path_rescan=True,
                            include_static_base=include_static_base,
                            include_cas_root_dir=bool(include_cas_root_dir),
                        )
            if not target_specs:
                logger.warning(
                    "drive account lsdir targeted scan has empty target_paths account_id=%s account_name=%s source=%s savepath=%s static_base=%s allow_static=%s",
                    account_id,
                    context.account_name,
                    source,
                    savepath,
                    context.lsdir_scope.get("static_cache_base_path"),
                    allow_static_path_rescan,
                )
            from contextlib import nullcontext
            from app.services import task_heartbeat

            hb_ctx = (
                nullcontext(job_ctx.heartbeat)
                if job_ctx is not None and getattr(job_ctx, "heartbeat", None) is not None
                else task_heartbeat.start_task(
                    f"drive_lsdir_scan:targeted:{context.account_id}",
                    kind="drive_lsdir_scan",
                    module="drive_lsdir_scan",
                    action="targeted_scan",
                    name=f"目录定向刷新（{context.account_name}）",
                    stage="scanning",
                    progress=f"定向刷新 {savepath or '/'}",
                    timeout_seconds=43200.0,
                )
            )
            with hb_ctx as hb_targeted:
                if job_ctx is not None:
                    job_ctx.update(stage="scanning", message=f"定向刷新 {context.account_name}:{savepath or '/'}")
                # 第十区 A-1：定向刷新开始前先等待对应目录上的活跃写协调锁释放，避免扫到解压/搬运中间态
                if target_specs and context.account_name:
                    acc_write_key = normalize_account_key(context.account_name)
                    wait_paths = [spec.full_path for spec in target_specs]
                    cleared = wait_until_writes_clear(acc_write_key, paths=wait_paths, timeout_seconds=15.0)
                    if not cleared:
                        logger.info(
                            "drive account lsdir targeted scan write lock still busy after 15s account_id=%s paths=%s (ABA guard active)",
                            account_id,
                            wait_paths,
                        )
                before = targeted_strm.snapshot(account_id, target_specs) if trigger_strm else None
                stats = _refresh_account_paths(
                    account_id=context.account_id,
                    drive_type=context.drive_type,
                    adapter=adapter,
                    target_paths=target_specs,
                    lsdir_scope=dict(context.lsdir_scope, targeted=True),
                    progress_hook=_build_refresh_progress_hook(int(account_id), hb=hb_targeted),
                    cancel_event=cancel_ev,
                    account_name=context.account_name,
                    prune_unchanged_dirs=False,
                    force_empty_overwrite=bool(force_empty_overwrite),
                )
                ops = _scan_strm_changes(context, target_specs, before, stats, include_existing=include_existing)
    except Exception as exc:
        failed_fid = getattr(exc, "fid", None) or failed_fid
        scan_error = str(exc).strip() or type(exc).__name__
        logger.exception(
            "drive account lsdir targeted scan failed account_id=%s source=%s failed_fid=%s target_paths=%s",
            account_id,
            source,
            failed_fid,
            [item.full_path for item in target_specs],
        )
    finally:
        if job_ctx is not None:
            job_status = "cancelled" if (cancel_ev is not None and cancel_ev.is_set()) else ("failed" if scan_error else "completed")
            cliff = getattr(stats, "strm_reason", "") == "output_cliff"
            stale = job_status == "completed" and not scan_is_complete(stats)
            job_ctx.finish(
                status="partial" if stale or cliff else job_status,
                stage="output_cliff" if cliff else ("aba_stale" if stats.aba_stale else "incomplete") if stale else ("done" if not scan_error else "failed"),
                message="STRM 输出骤降，已禁止删除，请复核扫描目录" if cliff else (f"扫描未完成，失败 {stats.failed_dirs}，冻结 {stats.cliff_frozen_dirs}，并发变动 {stats.aba_skipped_dirs}"
                         if stale else scan_error or f"定向刷新 {stats.scanned_dirs} 目录 / {stats.cached_items} 条目"),
                error=scan_error or None,
            )
        with _release_and_drain(int(account_id)):
            _finalize_refresh_status(int(account_id), stats=stats, error=scan_error, started_at=started_at)
            if not scan_error and trigger_strm:
                targeted_strm.dispatch(account_id, target_specs, ops, f"{source}.targeted")
        logger.info(
            "drive account lsdir targeted scan finished account_id=%s source=%s scanned_dirs=%s cached_items=%s duration_ms=%s failed_fid=%s target_paths=%s",
            account_id,
            source,
            stats.scanned_dirs,
            stats.cached_items,
            int((time.monotonic() - started_at) * 1000),
            failed_fid or "",
            [item.full_path for item in target_specs],
        )


_DEFAULT_TARGETED_SCAN_WORKER = _scan_drive_account_targeted_worker


def _load_scan_account_context(*, account_id: int, source: str, scan_label: str) -> ScanAccountContext | None:
    with SessionLocal() as db:
        account = db.get(DriveAccount, int(account_id))
        if account is None:
            logger.warning("drive account lsdir %s aborted: account not found account_id=%s source=%s", scan_label, account_id, source)
            return None
        from app.services.openlist_drive_plugin import is_openlist_account_dormant  # OL-INV-4：插件关闭时 openlist 账号静默休眠零扫盘
        dormant = is_openlist_account_dormant(account.drive_type, db=db)
        if dormant or str(getattr(account, "runtime_status", "") or "") != "active":
            logger.info("drive account lsdir %s skipped: inactive account_id=%s account_name=%s source=%s runtime_status=%s dormant=%s", scan_label, account_id, account.name, source, getattr(account, "runtime_status", None), dormant)
            return None
        runtime_config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
        runtime_cookie = AdapterRegistry.serialize_config(account.drive_type, runtime_config)
        lsdir_scope = _build_runtime_lsdir_scope(
            account_id=int(account.id),
            drive_type=str(account.drive_type or ""),
            runtime_config=runtime_config,
        )
        return ScanAccountContext(
            account_id=int(account.id),
            account_name=str(account.name or ""),
            drive_type=str(account.drive_type or ""),
            runtime_config=runtime_config,
            runtime_cookie=runtime_cookie,
            lsdir_scope=lsdir_scope,
        )


def _walk_account_tree(
    *,
    account_id: int,
    account_name: str,
    drive_type: str,
    adapter,
    lsdir_scope: dict[str, Any],
    progress_hook=None,
    cancel_event: threading.Event | None = None,
    force_empty_overwrite: bool = False,
) -> ScanStats:
    raw_base_paths = lsdir_scope.get("cache_base_paths")
    if isinstance(raw_base_paths, list) and raw_base_paths:
        cache_base_paths = [_normalize_parent_path(p) for p in raw_base_paths if str(p or "").strip()]
    else:
        single = _normalize_optional_scan_path(lsdir_scope.get("cache_base_path"))
        cache_base_paths = [single] if single else []
    static_base_path = _normalize_optional_scan_path(lsdir_scope.get("static_cache_base_path"))
    target_specs: list[TargetPathSpec] = []
    if cache_base_paths and should_rescan_lsdir_path(
        int(account_id),
        str(drive_type or ""),
        base_path=cache_base_paths[0],
        signature=lsdir_scope.get("lsdir_signature"),
    ):
        for base_path in cache_base_paths:
            excluded_subtrees: tuple[str, ...] = ()
            if (
                static_base_path
                and bool(lsdir_scope.get("static_within_cache"))
                and is_same_or_child_path(parent_path=base_path, child_path=static_base_path)
            ):
                excluded_subtrees = (static_base_path,)
            target_specs.append(
                TargetPathSpec(
                    full_path=base_path,
                    recursive=True,
                    is_static=False,
                    excluded_subtrees=excluded_subtrees,
                )
            )
    if static_base_path and should_rescan_static_path(
        int(account_id),
        str(drive_type or ""),
        static_path=static_base_path,
        signature=lsdir_scope.get("static_signature"),
    ):
        target_specs.append(TargetPathSpec(full_path=static_base_path, recursive=True, is_static=True))
    if not target_specs:
        return ScanStats()
    # 普通缓存刷新时一并刷新 CAS 文件生成目录（未配置 cas_root_dir 时自动跳过）
    target_specs = _append_cas_root_dir_target_paths(target_specs)
    return _refresh_account_paths(
        account_id=int(account_id),
        account_name=account_name,
        drive_type=str(drive_type or ""),
        adapter=adapter,
        target_paths=target_specs,
        lsdir_scope=lsdir_scope,
        progress_hook=progress_hook,
        cancel_event=cancel_event,
        force_empty_overwrite=bool(force_empty_overwrite),
    )


class _CompositeCancelEvent:
    """v2.50.0 (M-12): 合并外部 cancel_event 与账号级暂停信号，确保快扫响应手动暂停与优雅停机。"""

    def __init__(self, *events: threading.Event | None) -> None:
        self._events = [ev for ev in events if ev is not None]

    def is_set(self) -> bool:
        return any(ev.is_set() for ev in self._events)


def _try_baidu_fast_listall_prefill(
    *,
    account_id: int,
    drive_type: str,
    adapter: Any,
    adapter_cfg: Any,
    spec: TargetPathSpec,
    stats: ScanStats,
    queue: deque[tuple[str, TargetPathSpec]],
    cancel_event: threading.Event | None,
    progress_hook: Any,
    force_empty_overwrite: bool = False,
) -> bool:
    """v2.47.0 / v2.50.0 (M-12): 百度网盘启用 `fast_listall_enabled` 时优先执行二级分治 listall；接入暂停事件平滑回退 BFS。"""
    if str(drive_type or "").strip().lower() != "baidu":
        return False
    if not isinstance(adapter_cfg, dict) or not bool(adapter_cfg.get("fast_listall_enabled")):
        return False
    if not bool(spec.recursive) or not hasattr(adapter, "list_subtree_listall"):
        return False
    from app.services.lsdir_engine.baidu_fast import scan_baidu_divided_listall
    from app.services.lsdir_engine.cliff_guard import record_and_alert_protocol_drift

    eff_cancel = _CompositeCancelEvent(cancel_event, _get_account_pause_event(int(account_id)))
    fast_res = scan_baidu_divided_listall(
        adapter,
        account_id=int(account_id),
        base_path=spec.full_path,
        excluded_subtrees=spec.excluded_subtrees,
        cancel_event=eff_cancel,  # type: ignore[arg-type]
        progress_hook=progress_hook,
        session_factory=SessionLocal,
        force_empty_overwrite=bool(force_empty_overwrite),
    )
    stats.scanned_dirs += int(fast_res.get("scanned_dirs") or 0)
    stats.cached_items += int(fast_res.get("cached_items") or 0)
    for fp in list(fast_res.get("cliff_frozen_paths") or ()):
        if fp and fp not in stats.cliff_frozen_paths:
            stats.cliff_frozen_paths.append(fp)
            stats.cliff_frozen_dirs += 1
            stats.failed_dirs += 1
            record_and_alert_protocol_drift(
                account_key=f"scan:{account_id}:baidu",
                drive_type="baidu",
                channel="web",
                path=fp,
                reason=f"baidu_fast_cliff_drop_frozen:{fp}",
            )
    if bool(fast_res.get("paused")):
        stats.paused = True
    fallback_paths = list(fast_res.get("fallback_subtrees") or [])
    if not bool(fast_res.get("ok")) and not fallback_paths:
        return False
    for fb_path in fallback_paths:
        norm_fb = _normalize_parent_path(fb_path)
        queue.append(
            (
                norm_fb,
                TargetPathSpec(
                    full_path=norm_fb,
                    recursive=True,
                    is_static=bool(spec.is_static),
                    excluded_subtrees=spec.excluded_subtrees,
                ),
            )
        )
    return True


def _try_115_fast_flat_prefill(
    *,
    account_id: int,
    drive_type: str,
    adapter: Any,
    adapter_cfg: Any,
    fid: str,
    spec: TargetPathSpec,
    stats: ScanStats,
    cancel_event: threading.Event | None,
    progress_hook: Any,
    force_empty_overwrite: bool = False,
) -> bool:
    """v2.49.0: 115 网盘启用 `fast_flat_scan_enabled` 时优先执行 `show_dir=0` 扁平极速建库；失败或截断自动 Fail-Closed 回退标准 BFS。"""
    if str(drive_type or "").strip().lower() != "115":
        return False
    if not isinstance(adapter_cfg, dict) or not bool(adapter_cfg.get("fast_flat_scan_enabled")):
        return False
    if not bool(spec.recursive) or not hasattr(adapter, "list_subtree_files_flat"):
        return False
    from app.extensions.runtime.drive_op import infer_adapter_channel
    from app.services.lsdir_engine.cliff_guard import record_and_alert_protocol_drift
    from app.services import pro_engine_bridge

    eff_cancel = _CompositeCancelEvent(cancel_event, _get_account_pause_event(int(account_id)))
    fast_res = pro_engine_bridge.try_run_115_flat_scan(
        adapter,
        account_id=int(account_id),
        root_fid=str(fid or "0"),
        base_path=spec.full_path,
        excluded_subtrees=spec.excluded_subtrees,
        cancel_event=eff_cancel,  # type: ignore[arg-type]
        progress_hook=progress_hook,
        session_factory=SessionLocal,
        force_empty_overwrite=bool(force_empty_overwrite),
    )
    if fast_res is False:
        return False
    stats.scanned_dirs += int(fast_res.get("scanned_dirs") or 0)
    stats.cached_items += int(fast_res.get("cached_items") or 0)
    ch = infer_adapter_channel(adapter, adapter_cfg if isinstance(adapter_cfg, dict) else None)
    for fp in list(fast_res.get("cliff_frozen_paths") or ()):
        if fp and fp not in stats.cliff_frozen_paths:
            stats.cliff_frozen_paths.append(fp)
            stats.cliff_frozen_dirs += 1
            stats.failed_dirs += 1
            record_and_alert_protocol_drift(
                account_key=f"scan:{account_id}:115",
                drive_type="115",
                channel=ch,
                path=fp,
                reason=f"cloud115_fast_cliff_drop_frozen:{fp}",
            )
    if bool(fast_res.get("paused")):
        stats.paused = True
        return True
    if not bool(fast_res.get("ok")):
        logger.info("115 扁平极速建库回退标准 BFS account_id=%s path=%s reason=%s", account_id, spec.full_path, fast_res.get("error"))
        return False
    return True


def _refresh_account_paths(
    *,
    account_id: int,
    drive_type: str,
    adapter,
    target_paths: list[TargetPathSpec],
    lsdir_scope: dict[str, Any],
    progress_hook=None,
    request_interval_sec: float | None = None,
    cancel_event: threading.Event | None = None,
    account_name: str = "",
    prune_unchanged_dirs: bool = False,
    force_empty_overwrite: bool = False,
) -> ScanStats:
    """全量及同步、异步定向扫描共用同一账号锁，覆盖快速预填、分页和末批落库。"""
    from app.services import cache_freshness_coordinator as coordinator

    with coordinator.acquire_account_scan_domain(
        account_id, owner="lsdir_scan", priority=coordinator.CachePriority.P3_STATIC_OR_FULL_SCAN,
        blocking=True,
    ):
        return _refresh_account_paths_locked(
            account_id=account_id, drive_type=drive_type, adapter=adapter, target_paths=target_paths,
            lsdir_scope=lsdir_scope, progress_hook=progress_hook, request_interval_sec=request_interval_sec,
            cancel_event=cancel_event, account_name=account_name, prune_unchanged_dirs=prune_unchanged_dirs,
            force_empty_overwrite=force_empty_overwrite,
        )


def _refresh_account_paths_locked(
    *,
    account_id: int,
    drive_type: str,
    adapter,
    target_paths: list[TargetPathSpec],
    lsdir_scope: dict[str, Any],
    progress_hook=None,
    request_interval_sec: float | None = None,
    cancel_event: threading.Event | None = None,
    account_name: str = "",
    prune_unchanged_dirs: bool = False,
    force_empty_overwrite: bool = False,
) -> ScanStats:
    """v2.58.0 (P3-1): 目录扫盘编排门面，委托 lsdir_engine/{scan_checkpoint_state,wave_runner} 执行。"""
    from app.db.session import driver as db_driver
    from app.extensions.runtime.drive_op import get_drive_pacer
    from app.services.lsdir_engine.profiles import resolve_effective_scan_settings
    from app.services.lsdir_engine.scan_checkpoint_state import prepare_scan_targets_and_checkpoints
    from app.services.lsdir_engine.wave_runner import run_bfs_scan_waves

    adapter_cfg = getattr(adapter, "config", None) if adapter is not None else None
    is_sqlite_db = str(getattr(db_driver, "name", "") or "").lower().startswith("sqlite")
    eff_scan = resolve_effective_scan_settings(
        drive_type,
        runtime_config=adapter_cfg if isinstance(adapter_cfg, dict) else None,
        request_interval_sec=request_interval_sec,
        is_sqlite=is_sqlite_db,
    )
    current_rps = eff_scan.rps
    pacer_key = f"scan:{int(account_id)}:{str(drive_type or '').strip().lower()}"
    testing_fast = os.getenv("XXM_TESTING") == "1"
    scan_pacer = get_drive_pacer(
        pacer_key,
        base_rps=current_rps,
        min_rps=eff_scan.min_rps,
        max_rps=eff_scan.max_rps,
        jitter_ratio=0.0 if testing_fast else 0.15,
    )
    scan_pacer.update_target_rps(base_rps=current_rps, max_rps=eff_scan.max_rps)
    health_key = str(getattr(adapter, "_rate_limit_key", "") or pacer_key)
    stats = ScanStats(final_rps=round(current_rps, 3))
    eff_account_name = str(account_name or getattr(adapter, "account_name", "") or "").strip()
    acc_write_key = normalize_account_key(eff_account_name) if eff_account_name else ""

    prep = prepare_scan_targets_and_checkpoints(
        account_id=int(account_id),
        drive_type=str(drive_type or ""),
        adapter=adapter,
        adapter_cfg=adapter_cfg,
        target_paths=target_paths,
        lsdir_scope=lsdir_scope,
        stats=stats,
        progress_hook=progress_hook,
        cancel_event=cancel_event,
        force_empty_overwrite=bool(force_empty_overwrite),
    )
    if stats.paused:
        if prep.scoped:
            return stats
        cache_base_path = _normalize_optional_scan_path(lsdir_scope.get("cache_base_path"))
        paused_base = (
            cache_base_path
            if (prep.lsdir_targets and cache_base_path)
            else (
                prep.static_targets[0].full_path
                if prep.static_targets
                else (target_paths[0].full_path if target_paths else "/")
            )
        )
        paused_sig = (
            str(lsdir_scope.get("lsdir_signature") or "") or None
            if (prep.lsdir_targets and cache_base_path)
            else (str(lsdir_scope.get("static_signature") or "") or None)
        )
        mark_lsdir_scan_paused(
            int(account_id),
            str(drive_type or ""),
            base_path=paused_base,
            signature=paused_sig,
        )
        stats.pending_dirs = max(1, len(prep.queue))
        stats.final_rps = round(current_rps, 3)
        return stats

    return run_bfs_scan_waves(
        account_id=int(account_id),
        drive_type=str(drive_type or ""),
        adapter=adapter,
        adapter_cfg=adapter_cfg,
        eff_scan=eff_scan,
        scan_pacer=scan_pacer,
        health_key=health_key,
        eff_account_name=eff_account_name,
        acc_write_key=acc_write_key,
        prep=prep,
        lsdir_scope=lsdir_scope,
        stats=stats,
        progress_hook=progress_hook,
        cancel_event=cancel_event,
        prune_unchanged_dirs=bool(prune_unchanged_dirs),
        force_empty_overwrite=bool(force_empty_overwrite),
        testing_fast=testing_fast,
    )


def _wait_for_account_rate_limit(
    account_id: int,
    rate_limit_per_second: float,
    *,
    jitter_ratio: float | None = None,
    cancel_event: threading.Event | None = None,
) -> bool:
    rps = max(float(rate_limit_per_second or 0.0), 0.0001)
    base_interval = 1.0 / rps
    if jitter_ratio is None:
        eff_jitter = 0.0 if os.getenv("XXM_TESTING") == "1" else 0.25
    else:
        eff_jitter = max(0.0, min(0.5, float(jitter_ratio)))
    interval = base_interval * random.uniform(1.0 - eff_jitter, 1.0 + eff_jitter) if eff_jitter > 0 else base_interval
    account_key = int(account_id)
    while True:
        if _is_pause_requested(account_key, cancel_event):
            return False
        with _last_request_lock:
            now = time.monotonic()
            last = _last_request_at.get(account_key, 0.0)
            remaining = interval - (now - last)
            if remaining <= 0:
                _last_request_at[account_key] = now
                return True
        time.sleep(min(0.2, remaining))


def _extract_listing_items(
    action: str,
    resp: Any,
    *,
    drive_type: str = "",
    channel: str = "",
) -> list[dict[str, Any]]:
    from app.services.lsdir_engine.cliff_guard import extract_listing_items_strict

    return extract_listing_items_strict(action, resp, drive_type=drive_type, channel=channel)


def _schedule_full_scan_strm(*, source: str, prune_orphans: bool) -> bool:
    from app.services.dl302_strm import load_effective_strm_config, schedule_async_strm_rebuild

    try:
        with SessionLocal() as db:
            config = load_effective_strm_config(db, create_if_missing=False)
        if config.get("strm_enabled") and str(config.get("strm_prefix_url") or "").strip():
            schedule_async_strm_rebuild(trigger=source, persist_prefix_if_empty=False, prune_orphans=prune_orphans)
            return True  # 已在执行时调度器会合并下一轮
    except Exception:
        logger.exception("dl302 strm auto generation failed source=%s", source)
    return False


_BATCH_LSDIR_REFRESH_NAMESPACE = "lsdir_batch_refresh"


def get_batch_lsdir_cache_refresh_job(job_id: str) -> dict[str, Any]:
    """查询后台批量目录缓存刷新作业进度（统一托管于 BackgroundJobManager）。"""
    from app.services.background_jobs import background_job_manager

    key = str(job_id or "").strip()
    snap = background_job_manager.get(_BATCH_LSDIR_REFRESH_NAMESPACE, key)
    if snap is None:
        return {"found": False, "job_id": key}
    extra = snap.get("extra") if isinstance(snap.get("extra"), dict) else {}
    return {
        "found": True,
        "job_id": str(snap.get("job_id") or key),
        "status": str(snap.get("status") or "running"),
        "finished": bool(snap.get("finished", False)),
        "total_accounts": int(extra.get("total_accounts", snap.get("total") or 0)),
        "completed_accounts": int(extra.get("completed_accounts", snap.get("done") or 0)),
        "refreshed": list(extra.get("refreshed") or []),
        "error": snap.get("error"),
        "message": snap.get("message") or "",
    }


def _summarize_batch_refresh_status(out_results: list[dict[str, Any]]) -> tuple[str, str | None]:
    """P1-3 (M-14): 按实际 errors 推导状态（全错标 failed、部分错标 partial、全绿才 completed），杜绝伪绿。"""
    if not out_results:
        return "completed", None
    total_paths = sum(max(1, len(r.get("paths") or [])) for r in out_results)
    all_errors: list[str] = []
    for r in out_results:
        all_errors.extend([str(e) for e in (r.get("errors") or []) if str(e).strip()])
    if not all_errors:
        return "completed", None
    if len(all_errors) >= total_paths and all(int(r.get("scanned_dirs") or 0) == 0 for r in out_results):
        return "failed", "；".join(all_errors[:3])
    return "partial", "；".join(all_errors[:3])


def execute_batch_lsdir_cache_refresh_plan(
    plan: list[tuple[int, str, list[str]]],
    *,
    rescan_static: bool = False,
    force_empty_overwrite: bool = False,
    job_id: str | None = None,
    job_ctx: Any = None,
) -> list[dict[str, Any]]:
    """执行多账号批量路径定向刷新计划；接入 JobContext 时实时更新作业进度并准确标定 partial/failed。"""
    _ = job_id
    out_results: list[dict[str, Any]] = []
    for acc_id, acc_name, scan_paths in plan:
        if job_ctx is not None and getattr(job_ctx, "cancelled", False):
            break
        scanned_dirs = 0
        cached_items = 0
        errors: list[str] = []
        for p_item in scan_paths:
            if job_ctx is not None and getattr(job_ctx, "cancelled", False):
                break
            try:
                st = refresh_drive_account_lsdir_paths(
                    int(acc_id),
                    savepath=p_item,
                    relative_dir_paths=None,
                    source="api.drive_accounts.lsdir_cache_refresh.paths",
                    recursive_savepath=True,
                    allow_static_path_rescan=bool(rescan_static),
                    include_static_base=False,
                    wait_if_busy=True,
                    max_wait_seconds=30.0,
                    trigger_strm=False,
                    force_empty_overwrite=bool(force_empty_overwrite),
                )
                scanned_dirs += int(getattr(st, "scanned_dirs", 0) or 0)
                cached_items += int(getattr(st, "cached_items", 0) or 0)
                if int(getattr(st, "failed_dirs", 0) or 0) > 0:
                    errors.append(f"{p_item}: failed_dirs={st.failed_dirs}")
            except Exception as exc:
                errors.append(f"{p_item}: {exc}")
        out_results.append(
            {
                "account_id": int(acc_id),
                "account_name": acc_name,
                "paths": list(scan_paths),
                "scanned_dirs": scanned_dirs,
                "cached_items": cached_items,
                "errors": errors,
            }
        )
        if job_ctx is not None:
            job_ctx.update(
                stage="refreshing",
                done=len(out_results),
                total=len(plan),
                message=f"已刷新 {len(out_results)}/{len(plan)} 个账号",
                extra={
                    "total_accounts": len(plan),
                    "completed_accounts": len(out_results),
                    "refreshed": list(out_results),
                },
            )
    if job_ctx is not None:
        if bool(getattr(job_ctx, "cancelled", False)):
            job_ctx.finish(
                status="cancelled",
                stage="cancelled",
                done=len(out_results),
                total=len(plan),
                message=f"批量刷新已取消（已完成 {len(out_results)}/{len(plan)} 个账号）",
                extra={
                    "total_accounts": len(plan),
                    "completed_accounts": len(out_results),
                    "refreshed": list(out_results),
                },
            )
        else:
            final_status, err_summary = _summarize_batch_refresh_status(out_results)
            job_ctx.finish(
                status=final_status,
                stage="done" if final_status != "failed" else "failed",
                done=len(out_results),
                total=len(plan),
                message=err_summary or f"批量刷新完成（{len(out_results)} 个账号）",
                error=err_summary,
                extra={
                    "total_accounts": len(plan),
                    "completed_accounts": len(out_results),
                    "refreshed": list(out_results),
                },
            )
    return out_results


def submit_batch_lsdir_cache_refresh_job(
    plan: list[tuple[int, str, list[str]]],
    *,
    rescan_static: bool = False,
    force_empty_overwrite: bool = False,
) -> dict[str, Any]:
    """P1-3 (M-14): 通过 BackgroundJobManager 提交后台异步批量刷新作业（含 dedup_key 去重、终态淘汰与优雅停机）。"""
    import hashlib
    import json as _json
    from app.services.background_jobs import background_job_manager

    sig_payload = [
        (int(aid), sorted(str(p) for p in paths))
        for aid, _name, paths in sorted(plan, key=lambda x: int(x[0]))
    ]
    dedup_raw = _json.dumps(
        {
            "plan": sig_payload,
            "rescan_static": bool(rescan_static),
            "force_empty_overwrite": bool(force_empty_overwrite),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    dedup_key = "lsdir_batch:" + hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()[:16]

    def _runner(ctx: Any) -> list[dict[str, Any]]:
        return execute_batch_lsdir_cache_refresh_plan(
            list(plan),
            rescan_static=bool(rescan_static),
            force_empty_overwrite=bool(force_empty_overwrite),
            job_id=ctx.job_id,
            job_ctx=ctx,
        )

    snap = background_job_manager.submit(
        _BATCH_LSDIR_REFRESH_NAMESPACE,
        _runner,
        name=f"批量目录缓存刷新（{len(plan)} 个账号）",
        dedup_key=dedup_key,
        on_duplicate="return_existing",
        max_concurrency=2,
        initial_payload={
            "total_accounts": len(plan),
            "completed_accounts": 0,
            "refreshed": [],
        },
        stoppable=True,
    )
    return {
        "ok": True,
        "queued": True,
        "async": True,
        "job_id": str(snap.get("job_id") or ""),
        "status": str(snap.get("status") or "queued"),
        "total_accounts": len(plan),
        "refreshed": [],
    }
