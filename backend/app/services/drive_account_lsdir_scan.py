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

from app.core.settings import settings
from app.db.session import SessionLocal, is_lock_error
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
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
from app.services.dl302_strm import maybe_auto_generate_dl302_strm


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


def _submit_lsdir_scan_job(
    account_key: int,
    *,
    name: str,
    runner: Any,
) -> bool:
    """将账号目录扫盘提交至 BackgroundJobManager("lsdir_scan") 统一排队限流（零裸线程）。"""
    from app.services.background_jobs import background_job_manager

    def _on_queued_cancel() -> None:
        with _running_accounts_lock:
            _running_accounts.discard(account_key)
        try:
            refresh_status.mark_failed(account_key, error="cancelled")
        except Exception as exc:
            logger.debug("lsdir queued cancel status update skipped account_id=%s err=%s", account_key, exc)

    try:
        background_job_manager.submit(
            "lsdir_scan",
            runner,
            name=name,
            dedup_key=f"lsdir_scan:{account_key}",
            on_duplicate="return_existing",
            max_concurrency=_resolve_lsdir_scan_max_concurrency(),
            timeout_seconds=86400.0,
            stoppable=True,
            persist_oplog=False,
            on_cancel=_on_queued_cancel,
        )
        return True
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
    include_cas_root_dir: bool = True,
    status_kind: str = "",
    job_ctx: Any = None,
) -> None:
    """兼容单测直接 monkeypatch `_scan_drive_account_targeted_worker` 为 7 位置参数签名。"""
    if _scan_drive_account_targeted_worker is _DEFAULT_TARGETED_SCAN_WORKER:
        _scan_drive_account_targeted_worker(
            account_key,
            source,
            savepath,
            rel_dirs,
            recursive_savepath,
            allow_static_path_rescan,
            include_static_base,
            include_cas_root_dir=include_cas_root_dir,
            status_kind=status_kind,
            job_ctx=job_ctx,
        )
        return
    try:
        _scan_drive_account_targeted_worker(
            account_key,
            source,
            savepath,
            rel_dirs,
            recursive_savepath,
            allow_static_path_rescan,
            include_static_base,
        )
    finally:
        if job_ctx is not None:
            job_ctx.finish(status="completed", stage="done", message="done")


def _drain_pending_targeted_scan(account_id: int) -> bool:
    """扫描结束后若该账号有遇忙排队的定向刷新，立即通过 BackgroundJobManager 拉起下一批补刷。"""
    account_key = int(account_id)
    next_job: dict[str, Any] | None = None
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

    if next_job is None:
        return False
    job_source = str(next_job.get("source") or "queued_drain")
    job_savepath = str(next_job.get("savepath") or "/")
    job_rel_dirs = list(next_job.get("relative_dir_paths") or [])
    job_recursive = bool(next_job.get("recursive_savepath"))
    job_allow_static = bool(next_job.get("allow_static_path_rescan"))
    job_include_static = bool(next_job.get("include_static_base"))
    job_include_cas = bool(next_job.get("include_cas_root_dir", True))
    job_status_kind = str(next_job.get("status_kind") or refresh_status.KIND_TARGETED)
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


def scan_is_complete(
    stats: ScanStats | None = None,
    refresh_errors: list[str] | tuple[str, ...] | None = None,
    *,
    account_id: int | None = None,
    drive_type: str | None = None,
) -> bool:
    """D-25 统一扫描完整性判据：用于决定是否允许删除 STRM 孤儿，杜绝多处判据分叉。

    任一条件不完整均返回 False：
    1. `refresh_errors` 非空；
    2. `stats.failed_dirs > 0` 或 `stats.paused`；
    3. 指定账号的磁盘 `lsdir_scan_state` 处于 `running`/`failed`/`paused` 或仍有未完成断点。
    """
    if refresh_errors:
        return False
    if stats is not None and (int(getattr(stats, "failed_dirs", 0) or 0) > 0 or bool(getattr(stats, "paused", False))):
        return False
    if account_id is not None and drive_type:
        st = load_lsdir_scan_state(int(account_id), str(drive_type))
        if isinstance(st, dict):
            status = str(st.get("status") or "").strip().lower()
            if status in ("running", "failed", "paused"):
                return False
            cp = st.get("checkpoint")
            if isinstance(cp, dict):
                if (
                    (cp.get("pending_queue") or [])
                    or int(cp.get("queue_total") or 0) > 0
                    or bool(cp.get("queue_shards"))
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
    def __init__(self, fid: str, message: str):
        super().__init__(message)
        self.fid = str(fid or "")


def _normalize_optional_scan_path(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return _normalize_parent_path(text)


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
    static_within_cache = bool(derived.get("static_within_cache", False))
    return {
        "cache_base_path": cache_base_path,
        "cache_base_paths": cache_base_paths,
        "static_cache_base_path": static_cache_base_path,
        "static_within_cache": static_within_cache,
        "lsdir_signature": _build_lsdir_signature(account_id, drive_type, ",".join(cache_base_paths) if cache_base_paths else None),
        "static_signature": _build_static_signature(account_id, drive_type, static_cache_base_path),
    }


def _build_target_paths(savepath: str, relative_dir_paths: list[str] | None, *, recursive_savepath: bool) -> list[tuple[str, bool]]:
    normalized_savepath = _normalize_parent_path(savepath)
    target_paths: list[tuple[str, bool]] = [(normalized_savepath, bool(recursive_savepath))]
    seen_paths = {normalized_savepath}
    for raw in relative_dir_paths or []:
        relative = str(raw or "").strip().strip("/")
        full_path = normalized_savepath if not relative else _join_full_path(normalized_savepath, relative)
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
    if not cas_root_dir:
        return target_paths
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

    for full_path, recursive in raw_targets:
        normalized_path = _normalize_parent_path(full_path)
        if static_base_path and is_same_or_child_path(parent_path=static_base_path, child_path=normalized_path):
            if not allow_static_path_rescan:
                continue
            # R2-16 / R2-18: 允许定向重扫静态路径子树时，精确扫描目标子路径；
            # 仅当目标就是整个 static_base_path 且递归扫描时才标 is_static=True，避免局部子目录刷新覆盖静态全扫状态标记。
            is_full_static = bool(normalized_path == static_base_path and recursive)
            target_specs.append(
                TargetPathSpec(
                    full_path=normalized_path,
                    recursive=bool(recursive),
                    is_static=is_full_static,
                )
            )
            continue
        excluded_subtrees: tuple[str, ...] = ()
        if (
            not allow_static_path_rescan
            and static_base_path
            and bool(lsdir_scope.get("static_within_cache"))
            and is_same_or_child_path(parent_path=normalized_path, child_path=static_base_path)
        ):
            excluded_subtrees = (static_base_path,)
        target_specs.append(
            TargetPathSpec(
                full_path=normalized_path,
                recursive=bool(recursive),
                is_static=False,
                excluded_subtrees=excluded_subtrees,
            )
        )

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


def trigger_drive_account_lsdir_scan(account_id: int, source: str) -> bool:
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
        runner=lambda ctx: _scan_drive_account_worker(account_key, src_text, job_ctx=ctx),
    )


def trigger_drive_account_lsdir_targeted_scan(
    account_id: int,
    *,
    savepath: str,
    relative_dir_paths: list[str] | None,
    source: str,
    recursive_savepath: bool = False,
    allow_static_path_rescan: bool = False,
    include_static_base: bool = False,
) -> bool:
    account_key = int(account_id)
    normalized_savepath = _normalize_parent_path(savepath)
    rel_list = [str(item or "") for item in (relative_dir_paths or [])]
    src_text = str(source or "")

    with _running_accounts_lock:
        if account_key in _running_accounts:
            queue_list = _pending_targeted_scans.setdefault(account_key, [])
            rel_tuple = tuple(sorted(rel_list))
            dedup = (normalized_savepath, rel_tuple, bool(recursive_savepath))
            already = any(
                (
                    item.get("savepath"),
                    tuple(sorted(item.get("relative_dir_paths") or [])),
                    bool(item.get("recursive_savepath")),
                )
                == dedup
                for item in queue_list
            )
            if not already and len(queue_list) < 16:
                queue_list.append(
                    {
                        "savepath": normalized_savepath,
                        "relative_dir_paths": rel_list,
                        "source": src_text,
                        "recursive_savepath": bool(recursive_savepath),
                        "allow_static_path_rescan": bool(allow_static_path_rescan),
                        "include_static_base": bool(include_static_base),
                        "include_cas_root_dir": True,
                        "status_kind": refresh_status.KIND_TARGETED,
                    }
                )
            logger.info(
                "drive account lsdir targeted scan queued behind active scan account_id=%s source=%s savepath=%s pending=%s",
                account_key,
                source,
                normalized_savepath,
                len(queue_list),
            )
            return True
        _running_accounts.add(account_key)

    refresh_status.mark_queued(
        account_key,
        kind=refresh_status.KIND_TARGETED,
        source=src_text,
        savepath=normalized_savepath,
        target_dirs=len(rel_list),
    )
    return _submit_lsdir_scan_job(
        account_key,
        name=f"目录定向刷新（账号 #{account_key}）",
        runner=lambda ctx: _invoke_targeted_scan_worker(
            account_key,
            src_text,
            normalized_savepath,
            rel_list,
            bool(recursive_savepath),
            bool(allow_static_path_rescan),
            bool(include_static_base),
            include_cas_root_dir=True,
            status_kind=refresh_status.KIND_TARGETED,
            job_ctx=ctx,
        ),
    )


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

        # F-110 死线③：同步根目录变更或被清空时，必须全量清理该账号缓存，禁止新旧根目录混用
        if roots_changed or (not base_paths and not static_base_path):
            cleared = delete_drive_account_lsdir_cache_by_account(db, account_key)
            clear_lsdir_scan_state(account_key, str(account.drive_type or ""))
            if not base_paths and not static_base_path:
                clear_static_scan_state(account_key, str(account.drive_type or ""))
            logger.info(
                "drive account lsdir full clear on root change account_id=%s source=%s old_paths=%s new_paths=%s cleared=%s",
                account_key,
                source,
                prev_paths,
                base_paths,
                cleared,
            )
        if old_static_base_path and old_static_base_path != static_base_path:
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

    if not base_paths and not static_base_path:
        logger.info(
            "drive account lsdir rebuild skipped: missing cache_path account_id=%s source=%s cleared=%s static_cleared=%s",
            account_key,
            source,
            cleared,
            static_cleared,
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
        queued = trigger_drive_account_lsdir_scan(account_key, source=source)
    elif rebuild_dynamic and (base_path or static_base_path):
        queued = trigger_drive_account_lsdir_targeted_scan(
            account_key,
            savepath=base_path or static_base_path or "/",
            relative_dir_paths=None,
            recursive_savepath=True,
            source=source,
            allow_static_path_rescan=effective_allow_static,
            include_static_base=effective_allow_static,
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
    include_cas_root_dir: bool = True,
    allow_static_path_rescan: bool = False,
    include_static_base: bool = False,
    status_kind: str = "",
    trigger_strm: bool = True,
    request_interval_sec: float | None = None,
    cancel_event: threading.Event | None = None,
) -> ScanStats:
    account_key = int(account_id)
    normalized_savepath = _normalize_parent_path(savepath)
    status_kind_text = str(status_kind or refresh_status.KIND_TARGETED)
    refresh_status.mark_queued(
        account_key,
        kind=status_kind_text,
        source=str(source or ""),
        savepath=normalized_savepath,
        target_dirs=len(relative_dir_paths or []),
        dedup_key=refresh_status.build_dedup_key(
            kind=status_kind_text,
            savepath=normalized_savepath,
            relative_dirs=[str(item or "") for item in (relative_dir_paths or [])],
        ),
    )

    waited = 0.0
    while True:
        with _running_accounts_lock:
            if account_key not in _running_accounts:
                _running_accounts.add(account_key)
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
        stats = _refresh_account_paths(
            account_id=context.account_id,
            drive_type=context.drive_type,
            adapter=adapter,
            target_paths=target_specs,
            lsdir_scope=context.lsdir_scope,
            progress_hook=_build_refresh_progress_hook(account_key, progress_hook),
            request_interval_sec=request_interval_sec,
            cancel_event=cancel_event,
            account_name=context.account_name,
            prune_unchanged_dirs=not bool(allow_static_path_rescan),
        )
        def _post_scan_commit() -> None:
            # R2-65: 只在短事务里落运行日志并立刻提交，绝不在同一写事务内执行 18-27s 的 STRM 重建
            with SessionLocal() as db:
                try:
                    try:
                        from app.services import operation_logs

                        log_status = "skipped" if stats.paused else ("success" if int(stats.scanned_dirs or 0) > 0 else "skipped")
                        summary_text = (
                            f"目录缓存刷新已安全暂停（已保留断点）：{normalized_savepath}（已扫 {stats.scanned_dirs} 目录，待续扫 {stats.pending_dirs} 目录，条目 {stats.cached_items}）"
                            if stats.paused
                            else f"目录缓存刷新：{normalized_savepath}（目录 {stats.scanned_dirs}，条目 {stats.cached_items}）"
                        )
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
        if trigger_strm and not stats.paused:
            with SessionLocal() as strm_db:
                _trigger_dl302_strm_after_scan(
                    db=strm_db,
                    source=f"{source}.sync_targeted",
                    prune_orphans=scan_is_complete(stats, account_id=context.account_id, drive_type=context.drive_type),
                )
                strm_db.commit()
        return stats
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
        with _running_accounts_lock:
            _running_accounts.discard(account_key)
        _finalize_refresh_status(
            account_key,
            stats=stats,
            error=scan_error,
            started_at=started_at,
        )
        _drain_pending_targeted_scan(account_key)
        logger.info(
            "drive account lsdir sync targeted scan finished account_id=%s source=%s scanned_dirs=%s cached_items=%s duration_ms=%s failed_fid=%s target_paths=%s",
            account_key,
            source,
            stats.scanned_dirs,
            stats.cached_items,
            int((time.monotonic() - started_at) * 1000),
            failed_fid or "",
            [item.full_path for item in target_specs],
        )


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
) -> bool:
    """后台线程执行定向 lsdir 刷新；账号已有扫描在跑时等待其结束再刷，保证刷新不丢失。

    与 trigger_drive_account_lsdir_targeted_scan 的区别：后者遇到互斥直接放弃（skip-if-busy），
    本函数用于「同步任务结束后刷新新增文件目录」这类不允许丢失的场景（wait-if-busy）。

    skip_if_duplicate=True 时，相同账号 + 相同目标目录的刷新若已在排队/执行中则不重复入队，
    用于 dl302 通知重试、同一任务多次回调等场景。返回是否真正入队。
    """
    account_key = int(account_id)
    normalized_savepath = _normalize_parent_path(savepath)
    relative_dirs = [str(item or "") for item in (relative_dir_paths or [])]
    status_kind_text = str(status_kind or refresh_status.KIND_TARGETED)

    if not refresh_status.mark_queued(
        account_key,
        kind=status_kind_text,
        source=str(source or ""),
        savepath=normalized_savepath,
        target_dirs=len(relative_dirs),
        dedup_key=refresh_status.build_dedup_key(
            kind=status_kind_text,
            savepath=normalized_savepath,
            relative_dirs=relative_dirs,
        ),
        skip_if_duplicate=bool(skip_if_duplicate),
    ):
        logger.info(
            "drive account lsdir async refresh skipped: duplicate request account_id=%s source=%s savepath=%s",
            account_key,
            source,
            normalized_savepath,
        )
        return False

    src_text = str(source or "")
    with _running_accounts_lock:
        if account_key in _running_accounts:
            queue_list = _pending_targeted_scans.setdefault(account_key, [])
            rel_tuple = tuple(sorted(relative_dirs))
            dedup = (normalized_savepath, rel_tuple, bool(recursive_savepath))
            already = any(
                (
                    item.get("savepath"),
                    tuple(sorted(item.get("relative_dir_paths") or [])),
                    bool(item.get("recursive_savepath")),
                )
                == dedup
                for item in queue_list
            )
            if not already and len(queue_list) < 16:
                queue_list.append(
                    {
                        "savepath": normalized_savepath,
                        "relative_dir_paths": relative_dirs,
                        "source": src_text,
                        "recursive_savepath": bool(recursive_savepath),
                        "allow_static_path_rescan": False,
                        "include_static_base": False,
                        "include_cas_root_dir": bool(include_cas_root_dir),
                        "status_kind": status_kind_text,
                    }
                )
            logger.info(
                "drive account lsdir async refresh folded into pending queue account_id=%s source=%s savepath=%s pending=%s",
                account_key,
                source,
                normalized_savepath,
                len(queue_list),
            )
            return True
        _running_accounts.add(account_key)

    return _submit_lsdir_scan_job(
        account_key,
        name=f"目录异步刷新（账号 #{account_key}）",
        runner=lambda ctx: _invoke_targeted_scan_worker(
            account_key,
            src_text,
            normalized_savepath,
            relative_dirs,
            bool(recursive_savepath),
            False,
            False,
            include_cas_root_dir=bool(include_cas_root_dir),
            status_kind=status_kind_text,
            job_ctx=ctx,
        ),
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
        if state is None and total > 0:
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
    refresh_status.mark_completed(
        int(account_id),
        scanned_dirs=scanned_dirs,
        cached_items=cached_items,
        duration_ms=duration_ms,
    )


def _scan_drive_account_worker(account_id: int, source: str, *, job_ctx: Any = None) -> None:
    started_at = time.monotonic()
    failed_fid: str | None = None
    stats = ScanStats()
    scan_error: str = ""
    target_specs: list[TargetPathSpec] = []
    context = None
    cancel_ev = getattr(job_ctx, "cancel_event", None)
    try:
        with _acquire_global_scan_slot(account_id, source):
            context = _load_scan_account_context(account_id=account_id, source=source, scan_label="scan")
            if context is None:
                scan_error = "account_unavailable"
                return
            refresh_status.mark_running(
                int(account_id),
                drive_type=context.drive_type,
                kind=refresh_status.KIND_FULL,
                source=str(source or ""),
                savepath=str(context.lsdir_scope.get("cache_base_path") or ""),
            )
            adapter = AdapterFactory.create_adapter(
                context.drive_type,
                context.runtime_cookie,
                config=context.runtime_config,
                account_name=context.account_name,
            )
            if adapter is None:
                logger.warning(
                    "drive account lsdir scan aborted: adapter unavailable account_id=%s account_name=%s drive_type=%s source=%s",
                    account_id,
                    context.account_name,
                    context.drive_type,
                    source,
                )
                scan_error = "adapter_unavailable"
                return
            if not getattr(adapter, "is_active", False):
                ok = adapter.init()
                if not ok:
                    logger.warning(
                        "drive account lsdir scan aborted: adapter init failed account_id=%s account_name=%s drive_type=%s source=%s",
                        account_id,
                        context.account_name,
                        context.drive_type,
                        source,
                    )
                    scan_error = "adapter_init_failed"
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
                    drive_type=context.drive_type,
                    adapter=adapter,
                    lsdir_scope=context.lsdir_scope,
                    progress_hook=_build_refresh_progress_hook(int(account_id), hb=hb_full),
                    cancel_event=cancel_ev,
                )
                if not stats.paused:
                    hb_full.beat(stage="strm_sync", progress="扫描完成，按需联动 STRM...")
                    with SessionLocal() as db:
                        _trigger_dl302_strm_after_scan(
                            db=db,
                            source=f"{source}.full",
                            prune_orphans=scan_is_complete(stats, account_id=context.account_id, drive_type=context.drive_type),
                        )
                        db.commit()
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
            job_status = "cancelled" if (cancel_ev is not None and cancel_ev.is_set()) else ("failed" if scan_error else "completed")
            job_ctx.finish(
                status=job_status,
                stage="done" if not scan_error else "failed",
                message=scan_error or f"扫描 {stats.scanned_dirs} 目录 / {stats.cached_items} 条目",
                error=scan_error or None,
            )
        with _running_accounts_lock:
            _running_accounts.discard(int(account_id))
        _finalize_refresh_status(
            int(account_id),
            stats=stats,
            error=scan_error,
            started_at=started_at,
        )
        _drain_pending_targeted_scan(int(account_id))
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
    include_cas_root_dir: bool = True,
    status_kind: str = "",
    job_ctx: Any = None,
) -> None:
    started_at = time.monotonic()
    failed_fid: str | None = None
    stats = ScanStats()
    target_specs: list[TargetPathSpec] = []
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
                int(account_id),
                drive_type=context.drive_type,
                kind=eff_kind,
                source=str(source or ""),
                savepath=str(savepath or ""),
            )
            adapter = AdapterFactory.create_adapter(
                context.drive_type,
                context.runtime_cookie,
                config=context.runtime_config,
                account_name=context.account_name,
            )
            if adapter is None:
                logger.warning(
                    "drive account lsdir targeted scan aborted: adapter unavailable account_id=%s account_name=%s drive_type=%s source=%s",
                    account_id,
                    context.account_name,
                    context.drive_type,
                    source,
                )
                scan_error = "adapter_unavailable"
                return
            if not getattr(adapter, "is_active", False):
                ok = adapter.init()
                if not ok:
                    logger.warning(
                        "drive account lsdir targeted scan aborted: adapter init failed account_id=%s account_name=%s drive_type=%s source=%s",
                        account_id,
                        context.account_name,
                        context.drive_type,
                        source,
                    )
                    scan_error = "adapter_init_failed"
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
                        st_total = int(
                            get_drive_account_lsdir_cache_subtree_freshness(
                                check_db, account_id=context.account_id, full_path=static_base
                            ).get("total")
                            or 0
                        )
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
                stats = _refresh_account_paths(
                    account_id=context.account_id,
                    drive_type=context.drive_type,
                    adapter=adapter,
                    target_paths=target_specs,
                    lsdir_scope=context.lsdir_scope,
                    progress_hook=_build_refresh_progress_hook(int(account_id), hb=hb_targeted),
                    cancel_event=cancel_ev,
                    account_name=context.account_name,
                    prune_unchanged_dirs=False,
                )
                hb_targeted.beat(stage="strm_sync", progress="定向扫描完成，按需联动 STRM...")
                with SessionLocal() as db:
                    _trigger_dl302_strm_after_scan(
                        db=db,
                        source=f"{source}.targeted",
                        prune_orphans=scan_is_complete(stats, account_id=context.account_id, drive_type=context.drive_type),
                    )
                    db.commit()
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
            job_ctx.finish(
                status=job_status,
                stage="done" if not scan_error else "failed",
                message=scan_error or f"定向刷新 {stats.scanned_dirs} 目录 / {stats.cached_items} 条目",
                error=scan_error or None,
            )
        with _running_accounts_lock:
            _running_accounts.discard(int(account_id))
        _finalize_refresh_status(
            int(account_id),
            stats=stats,
            error=scan_error,
            started_at=started_at,
        )
        _drain_pending_targeted_scan(int(account_id))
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
        if str(getattr(account, "runtime_status", "") or "") != "active":
            logger.info(
                "drive account lsdir %s skipped: inactive account_id=%s account_name=%s source=%s runtime_status=%s",
                scan_label,
                account_id,
                account.name,
                source,
                getattr(account, "runtime_status", None),
            )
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
    drive_type: str,
    adapter,
    lsdir_scope: dict[str, Any],
    progress_hook=None,
    cancel_event: threading.Event | None = None,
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
        drive_type=str(drive_type or ""),
        adapter=adapter,
        target_paths=target_specs,
        lsdir_scope=lsdir_scope,
        progress_hook=progress_hook,
        cancel_event=cancel_event,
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
) -> bool:
    """v2.47.0 / v2.50.0 (M-12): 百度网盘启用 `fast_listall_enabled` 时优先执行二级分治 listall；接入暂停事件平滑回退 BFS。"""
    if str(drive_type or "").strip().lower() != "baidu":
        return False
    if not isinstance(adapter_cfg, dict) or not bool(adapter_cfg.get("fast_listall_enabled")):
        return False
    if not bool(spec.recursive) or not hasattr(adapter, "list_subtree_listall"):
        return False
    from app.services.lsdir_engine.baidu_fast import scan_baidu_divided_listall

    eff_cancel = _CompositeCancelEvent(cancel_event, _get_account_pause_event(int(account_id)))
    fast_res = scan_baidu_divided_listall(
        adapter,
        account_id=int(account_id),
        base_path=spec.full_path,
        excluded_subtrees=spec.excluded_subtrees,
        cancel_event=eff_cancel,  # type: ignore[arg-type]
        progress_hook=progress_hook,
        session_factory=SessionLocal,
    )
    stats.scanned_dirs += int(fast_res.get("scanned_dirs") or 0)
    stats.cached_items += int(fast_res.get("cached_items") or 0)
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
) -> bool:
    """v2.49.0: 115 网盘启用 `fast_flat_scan_enabled` 时优先执行 `show_dir=0` 扁平极速建库；失败或截断自动 Fail-Closed 回退标准 BFS。"""
    if str(drive_type or "").strip().lower() != "115":
        return False
    if not isinstance(adapter_cfg, dict) or not bool(adapter_cfg.get("fast_flat_scan_enabled")):
        return False
    if not bool(spec.recursive) or not hasattr(adapter, "list_subtree_files_flat"):
        return False
    from app.services.lsdir_engine.cloud115_fast import scan_115_flat_subtree

    eff_cancel = _CompositeCancelEvent(cancel_event, _get_account_pause_event(int(account_id)))
    fast_res = scan_115_flat_subtree(
        adapter,
        account_id=int(account_id),
        root_fid=str(fid or "0"),
        base_path=spec.full_path,
        excluded_subtrees=spec.excluded_subtrees,
        cancel_event=eff_cancel,  # type: ignore[arg-type]
        progress_hook=progress_hook,
        session_factory=SessionLocal,
    )
    stats.scanned_dirs += int(fast_res.get("scanned_dirs") or 0)
    stats.cached_items += int(fast_res.get("cached_items") or 0)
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
) -> ScanStats:
    from app.db.session import driver as db_driver
    from app.extensions.runtime.drive_op import (
        DriveErrorKind,
        account_health_gatekeeper,
        classify_drive_error,
        get_drive_pacer,
    )
    from app.services.lsdir_engine.pipeline import (
        DirBatchBuffer,
        PendingDirPersist,
        fetch_dir_wave,
        persist_dir_batch_in_single_tx,
    )
    from app.services.lsdir_engine.profiles import resolve_effective_scan_settings

    adapter_cfg = getattr(adapter, "config", None) if adapter is not None else None
    # M-19: SQLAlchemy 驱动名为 "sqlite3" 而非 "sqlite"，用 startswith("sqlite") 对齐
    is_sqlite_db = str(getattr(db_driver, "name", "") or "").lower().startswith("sqlite")
    eff_scan = resolve_effective_scan_settings(
        drive_type,
        runtime_config=adapter_cfg if isinstance(adapter_cfg, dict) else None,
        request_interval_sec=request_interval_sec,
        is_sqlite=is_sqlite_db,
    )
    current_rps = eff_scan.rps
    active_concurrency = eff_scan.concurrency
    pacer_key = f"scan:{int(account_id)}:{str(drive_type or '').strip().lower()}"
    scan_pacer = get_drive_pacer(
        pacer_key,
        base_rps=current_rps,
        min_rps=eff_scan.min_rps,
        max_rps=eff_scan.max_rps,
        jitter_ratio=0.0 if os.getenv("XXM_TESTING") == "1" else 0.15,
    )
    scan_pacer.update_target_rps(base_rps=current_rps, max_rps=eff_scan.max_rps)
    health_key = str(getattr(adapter, "_rate_limit_key", "") or pacer_key)
    stats = ScanStats(final_rps=round(current_rps, 3))
    queue: deque[tuple[str, TargetPathSpec]] = deque()
    visited_paths: dict[tuple[str, bool], None] = {}
    static_targets: list[TargetPathSpec] = []
    lsdir_targets: list[TargetPathSpec] = []
    static_signature = lsdir_scope.get("static_signature")
    lsdir_signature = lsdir_scope.get("lsdir_signature")
    cache_base_path = _normalize_optional_scan_path(lsdir_scope.get("cache_base_path"))
    resumed_lsdir_base: str | None = None
    eff_account_name = str(account_name or getattr(adapter, "account_name", "") or "").strip()
    acc_write_key = normalize_account_key(eff_account_name) if eff_account_name else ""
    aba_dirty_dirs: list[str] = []

    for spec in target_paths:
        normalized_path = _normalize_parent_path(spec.full_path)
        if is_path_excluded(normalized_path, spec.excluded_subtrees):
            continue
        normalized_spec = TargetPathSpec(
            full_path=normalized_path,
            recursive=bool(spec.recursive),
            is_static=bool(spec.is_static),
            excluded_subtrees=tuple(spec.excluded_subtrees),
        )
        if normalized_spec.is_static:
            static_targets.append(normalized_spec)
            mark_static_scan_running(
                int(account_id),
                str(drive_type or ""),
                static_path=normalized_spec.full_path,
                signature=str(static_signature or "") or None,
            )
            # 80T 静态归档大库同样支持断点续扫（当动态路径为空或未提前恢复断点时检查静态路径断点）
            if not cache_base_path and normalized_spec.recursive:
                cp = load_lsdir_scan_checkpoint(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=normalized_spec.full_path,
                    signature=str(static_signature or "") or None,
                )
                mark_lsdir_scan_running(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=normalized_spec.full_path,
                    signature=str(static_signature or "") or None,
                )
                if cp is not None:
                    restored_q = _deserialize_queue_from_checkpoint(cp.get("pending_queue") or [])
                    if restored_q:
                        queue.extend(restored_q)
                        for item in cp.get("visited_keys") or []:
                            if isinstance(item, (list, tuple)) and len(item) == 2:
                                visited_paths[(str(item[0]), bool(item[1]))] = None
                        resumed_lsdir_base = normalized_spec.full_path
                        stats.resumed_from_checkpoint = True
                        stats.visited_total = int(cp.get("visited_total") or len(visited_paths))
                        if bool(cp.get("truncated")):
                            stats.resume_partial = True
                        logger.info(
                            "drive account static lsdir scan resumed from checkpoint account_id=%s drive_type=%s base_path=%s pending=%s visited=%s",
                            account_id,
                            drive_type,
                            normalized_spec.full_path,
                            len(restored_q),
                            len(visited_paths),
                        )
                        continue
        elif cache_base_path and normalized_spec.full_path == cache_base_path and normalized_spec.recursive:
            lsdir_targets.append(normalized_spec)
            # 防护 3：启动全量递归扫盘前检查同路径+同签名的未完成断点，命中则跳过已扫目录直接续扫
            cp = load_lsdir_scan_checkpoint(
                int(account_id),
                str(drive_type or ""),
                base_path=normalized_spec.full_path,
                signature=str(lsdir_signature or "") or None,
            )
            mark_lsdir_scan_running(
                int(account_id),
                str(drive_type or ""),
                base_path=normalized_spec.full_path,
                signature=str(lsdir_signature or "") or None,
            )
            if cp is not None:
                restored_q = _deserialize_queue_from_checkpoint(cp.get("pending_queue") or [])
                if restored_q:
                    queue.extend(restored_q)
                    for item in cp.get("visited_keys") or []:
                        if isinstance(item, (list, tuple)) and len(item) == 2:
                            visited_paths[(str(item[0]), bool(item[1]))] = None
                    resumed_lsdir_base = normalized_spec.full_path
                    stats.resumed_from_checkpoint = True
                    stats.visited_total = int(cp.get("visited_total") or len(visited_paths))
                    if bool(cp.get("truncated")):
                        stats.resume_partial = True
                        logger.warning(
                            "drive account lsdir scan checkpoint truncated account_id=%s drive_type=%s missing_visited=%s",
                            account_id,
                            drive_type,
                            int(cp.get("missing_visited_count") or 0),
                        )
                    logger.info(
                        "drive account lsdir scan resumed from checkpoint account_id=%s drive_type=%s base_path=%s pending=%s visited=%s partial=%s",
                        account_id,
                        drive_type,
                        normalized_spec.full_path,
                        len(restored_q),
                        len(visited_paths),
                        stats.resume_partial,
                    )
                    continue
        elif normalized_spec.recursive and not resumed_lsdir_base:
            # P1-R9 (M-18): strm_scan_path != cache_base_path 的自定义递归目标同样加载未完成断点续扫
            custom_sig = str(lsdir_signature or static_signature or "") or None
            cp = load_lsdir_scan_checkpoint(
                int(account_id),
                str(drive_type or ""),
                base_path=normalized_spec.full_path,
                signature=custom_sig,
            )
            if cp is not None:
                restored_q = _deserialize_queue_from_checkpoint(cp.get("pending_queue") or [])
                if restored_q:
                    mark_lsdir_scan_running(
                        int(account_id),
                        str(drive_type or ""),
                        base_path=normalized_spec.full_path,
                        signature=custom_sig,
                    )
                    queue.extend(restored_q)
                    for item in cp.get("visited_keys") or []:
                        if isinstance(item, (list, tuple)) and len(item) == 2:
                            visited_paths[(str(item[0]), bool(item[1]))] = None
                    resumed_lsdir_base = normalized_spec.full_path
                    stats.resumed_from_checkpoint = True
                    stats.visited_total = int(cp.get("visited_total") or len(visited_paths))
                    if bool(cp.get("truncated")):
                        stats.resume_partial = True
                    logger.info(
                        "drive account custom recursive lsdir scan resumed from checkpoint account_id=%s drive_type=%s base_path=%s pending=%s visited=%s",
                        account_id,
                        drive_type,
                        normalized_spec.full_path,
                        len(restored_q),
                        len(visited_paths),
                    )
                    continue
        fid = _resolve_dir_fid(adapter, normalized_path)
        if not fid:
            def _delete_missing_subtree() -> None:
                with SessionLocal() as db:
                    try:
                        delete_drive_account_lsdir_cache_subtree_by_path(
                            db,
                            account_id=int(account_id),
                            full_path=normalized_path,
                        )
                        db.commit()
                    except Exception:
                        db.rollback()
                        raise

            _with_lock_retry(_delete_missing_subtree)
            if normalized_spec.is_static:
                mark_static_scan_failed(
                    int(account_id),
                    str(drive_type or ""),
                    static_path=normalized_spec.full_path,
                    signature=str(static_signature or "") or None,
                    error="static_path_not_found",
                )
            elif cache_base_path and normalized_spec.full_path == cache_base_path and normalized_spec.recursive:
                mark_lsdir_scan_failed(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=normalized_spec.full_path,
                    signature=str(lsdir_signature or "") or None,
                    error="cache_path_not_found",
                )
            continue
        if _try_baidu_fast_listall_prefill(
            account_id=int(account_id),
            drive_type=str(drive_type or ""),
            adapter=adapter,
            adapter_cfg=adapter_cfg,
            spec=normalized_spec,
            stats=stats,
            queue=queue,
            cancel_event=cancel_event,
            progress_hook=progress_hook,
        ):
            if stats.paused:
                break
            continue
        if _try_115_fast_flat_prefill(
            account_id=int(account_id),
            drive_type=str(drive_type or ""),
            adapter=adapter,
            adapter_cfg=adapter_cfg,
            fid=str(fid),
            spec=normalized_spec,
            stats=stats,
            cancel_event=cancel_event,
            progress_hook=progress_hook,
        ):
            if stats.paused:
                break
            continue
        queue.append((fid, normalized_spec))

    if stats.paused:
        # B-09: 极速预扫（115 扁平 / 百度 listall）阶段暂停时绝不继续跑后续目标或落盘 completed，必须明确写入 paused 状态
        paused_base = (
            cache_base_path
            if (lsdir_targets and cache_base_path)
            else (
                static_targets[0].full_path
                if static_targets
                else (target_paths[0].full_path if target_paths else "/")
            )
        )
        paused_sig = (
            str(lsdir_signature or "") or None
            if (lsdir_targets and cache_base_path)
            else (str(static_signature or "") or None)
        )
        mark_lsdir_scan_paused(
            int(account_id),
            str(drive_type or ""),
            base_path=paused_base,
            signature=paused_sig,
        )
        stats.pending_dirs = max(1, len(queue))
        stats.final_rps = round(current_rps, 3)
        return stats

    testing_fast = os.getenv("XXM_TESTING") == "1"
    backoffs = (0.01, 0.02, 0.03) if testing_fast else _LSDIR_RETRY_BACKOFFS
    local_db_backoffs = (0.01, 0.01) if testing_fast else _LOCAL_DB_BACKOFFS
    consecutive_failures = 0
    local_db_consecutive = 0
    db_requeue_counts: dict[tuple[str, bool], int] = {}

    def _build_checkpoint_dict() -> dict[str, Any]:
        return {
            "saved_at": utc_naive_now().isoformat(),
            "scanned_dirs": int(stats.scanned_dirs),
            "cached_items": int(stats.cached_items),
            "failed_dirs": int(stats.failed_dirs),
            "pending_queue": _serialize_queue_for_checkpoint(queue),
            "visited_keys": [[k[0], k[1]] for k in visited_paths],
        }

    # M-18: 当 strm_sync 递归扫描自定义 strm_scan_path（!= cache_base_path）时，同样跟踪可断点续扫的递归根路径
    recursive_fallback_targets = [
        TargetPathSpec(
            full_path=_normalize_parent_path(sp.full_path),
            recursive=bool(sp.recursive),
            is_static=bool(sp.is_static),
            excluded_subtrees=tuple(sp.excluded_subtrees),
        )
        for sp in target_paths
        if bool(sp.recursive) and not is_path_excluded(_normalize_parent_path(sp.full_path), sp.excluded_subtrees)
    ]
    checkpoint_base_path = (
        cache_base_path
        if (lsdir_targets and cache_base_path)
        else (
            static_targets[0].full_path
            if (static_targets and static_targets[0].recursive)
            else (recursive_fallback_targets[0].full_path if recursive_fallback_targets else None)
        )
    )
    checkpoint_signature = (
        str(lsdir_signature or "") or None
        if (lsdir_targets and cache_base_path)
        else (
            str(static_signature or "") or None
            if (static_targets and static_targets[0].recursive)
            else (str(lsdir_signature or static_signature or "") or None)
        )
    )
    fallback_tracked_recursive = bool(
        not lsdir_targets
        and not (static_targets and static_targets[0].recursive)
        and checkpoint_base_path
    )
    if fallback_tracked_recursive and checkpoint_base_path:
        mark_lsdir_scan_running(
            int(account_id),
            str(drive_type or ""),
            base_path=checkpoint_base_path,
            signature=checkpoint_signature,
        )

    def _persist_checkpoint_if_full() -> dict[str, Any] | None:
        if not checkpoint_base_path or not queue:
            return None
        # v2.51.0: 若队列中仅剩静态大库待续扫（如动态区已扫完、剩 /Emby），断点路径精准落为静态大库路径，避免界面错显转存目录
        eff_cp_base = checkpoint_base_path
        eff_cp_sig = checkpoint_signature
        if static_targets and all(bool(item_spec.is_static) for (_qfid, item_spec) in queue):
            eff_cp_base = static_targets[0].full_path
            eff_cp_sig = str(static_signature or "") or eff_cp_sig
        try:
            return save_lsdir_scan_checkpoint(
                int(account_id),
                str(drive_type or ""),
                base_path=eff_cp_base,
                signature=eff_cp_sig,
                pending_queue=_serialize_queue_for_checkpoint(queue),
                visited_keys=[[k[0], k[1]] for k in visited_paths],
                scanned_dirs=stats.scanned_dirs,
                cached_items=stats.cached_items,
                failed_dirs=stats.failed_dirs,
            )
        except Exception as cp_exc:
            logger.warning("save lsdir scan checkpoint failed account_id=%s err=%s", account_id, cp_exc)
            return None

    batch_buffer = DirBatchBuffer(
        max_dirs=1 if testing_fast else eff_scan.batch_commit_dirs,
        max_items=eff_scan.batch_commit_items,
    )

    def _enqueue_children_and_update_stats(
        persisted_pairs: list[tuple[PendingDirPersist, list[dict[str, Any]]]],
        pruned_child_paths: set[str] | None = None,
    ) -> None:
        nonlocal local_db_consecutive
        local_db_consecutive = 0
        pruned_set = pruned_child_paths or set()
        for entry, norm_items in persisted_pairs:
            stats.scanned_dirs += 1
            stats.cached_items += len(norm_items)
            stats.final_rps = round(current_rps, 3)
            if progress_hook is not None:
                try:
                    progress_hook(stats, entry.parent_path, len(queue))
                except Exception as hook_exc:
                    logger.debug("lsdir scan progress_hook error account_id=%s: %s", account_id, hook_exc)
            if entry.spec.recursive:
                for item in norm_items:
                    if not bool(item.get("is_dir")):
                        continue
                    child_fid = str(item.get("fid") or "").strip()
                    child_path = str(item.get("full_path") or "").strip() or entry.parent_path
                    if not child_fid or is_path_excluded(child_path, entry.spec.excluded_subtrees):
                        continue
                    if prune_unchanged_dirs and not entry.spec.is_static and child_path in pruned_set:
                        stats.mtime_pruned_dirs += 1
                        continue
                    queue.append(
                        (
                            child_fid,
                            TargetPathSpec(
                                full_path=child_path,
                                recursive=True,
                                is_static=entry.spec.is_static,
                                excluded_subtrees=entry.spec.excluded_subtrees,
                            ),
                        )
                    )
            if stats.scanned_dirs % _CHECKPOINT_SAVE_INTERVAL == 0:
                _persist_checkpoint_if_full()

    dead_letter_dirs: list[tuple[str, TargetPathSpec, tuple[str, bool], str]] = []
    dead_letter_round = 0
    dead_letter_active_keys: set[tuple[str, bool]] = set()
    final_failed_queue: deque[tuple[str, TargetPathSpec]] = deque()

    def _restore_in_flight_to_queue(
        *,
        extra_items: list[tuple[str, TargetPathSpec, tuple[str, bool]]] | None = None,
    ) -> None:
        """M-18: 暂停、熔断或本地 DB 连续失败中止前，统一把未落盘缓冲/波次剩余/dead_letter_dirs/终态失败目录回填队头，防断点漏目录。"""
        if extra_items:
            for e_fid, e_spec, e_vkey in reversed(extra_items):
                visited_paths.pop(e_vkey, None)
                queue.appendleft((str(e_fid), e_spec))
        if dead_letter_dirs:
            for dl_fid, dl_spec, dl_vkey, _dl_err in reversed(dead_letter_dirs):
                visited_paths.pop(dl_vkey, None)
                queue.appendleft((str(dl_fid), dl_spec))
            dead_letter_dirs.clear()
        if final_failed_queue:
            for ff_fid, ff_spec in reversed(list(final_failed_queue)):
                visited_paths.pop((str(ff_fid), bool(ff_spec.is_static)), None)
                queue.appendleft((str(ff_fid), ff_spec))
            final_failed_queue.clear()

    def _record_terminal_failed_dir(pfid_val: str, sp_val: TargetPathSpec, err_obj: Exception | str) -> None:
        stats.failed_dirs += 1
        p_norm = str(sp_val.full_path or "").strip()
        if p_norm and p_norm not in stats.failed_dir_paths and len(stats.failed_dir_paths) < 50:
            stats.failed_dir_paths.append(p_norm)
        # 必须从 visited_paths 移除顽固失败目录，确保下次点击「一键补扫遗漏」从断点续扫时不会将其误判为已访问而跳过
        visited_paths.pop((str(pfid_val), bool(sp_val.is_static)), None)
        final_failed_queue.append((str(pfid_val), sp_val))
        logger.warning(
            "lsdir scan terminal failed dir account_id=%s drive_type=%s fid=%s path=%s failed_dirs=%s round=%s err=%s",
            account_id,
            drive_type,
            pfid_val,
            p_norm,
            stats.failed_dirs,
            dead_letter_round,
            err_obj,
        )

    def _flush_batch_buffer(
        *,
        force: bool = False,
        extra_unprocessed: list[tuple[str, TargetPathSpec, tuple[str, bool]]] | None = None,
    ) -> bool:
        """提交当前攒批目录；成功返回 True，本地 DB 失败后按规则重排并视阈值决定是否中止。"""
        nonlocal local_db_consecutive
        if len(batch_buffer) == 0:
            return True
        if not force and not batch_buffer.should_flush():
            return True
        pending_entries = batch_buffer.pop_all()
        pruned_paths: set[str] = set()
        try:
            persisted = _persist_with_local_db_backoff(
                lambda: persist_dir_batch_in_single_tx(
                    account_id=int(account_id),
                    drive_type=str(drive_type or ""),
                    entries=pending_entries,
                    enable_mtime_prune=bool(prune_unchanged_dirs),
                    acc_write_key=acc_write_key,
                    pruned_paths_out=pruned_paths,
                ),
                is_paused=lambda: _is_pause_requested(account_id, cancel_event),
                delays=local_db_backoffs,
            )
            if not persisted and pending_entries:
                persisted = [(e, []) for e in pending_entries]
            _enqueue_children_and_update_stats(persisted, pruned_paths)
            return True
        except _LocalDbPersistError as db_exc:
            # 批量写失败时降级为逐目录落盘以精确隔离问题目录，绝不丢数据
            for entry_idx, entry in enumerate(pending_entries):
                single_pruned: set[str] = set()
                try:
                    one_persisted = _persist_with_local_db_backoff(
                        lambda e=entry, sp=single_pruned: persist_dir_batch_in_single_tx(
                            account_id=int(account_id),
                            drive_type=str(drive_type or ""),
                            entries=[e],
                            enable_mtime_prune=bool(prune_unchanged_dirs),
                            acc_write_key=acc_write_key,
                            pruned_paths_out=sp,
                        ),
                        is_paused=lambda: _is_pause_requested(account_id, cancel_event),
                        delays=local_db_backoffs,
                    )
                    _enqueue_children_and_update_stats(one_persisted, single_pruned)
                except _LocalDbPersistError as single_exc:
                    # M-19: 确定性 DB 约束/超长数据异常不重排打网盘，直接记为终态失败目录
                    if bool(getattr(single_exc, "deterministic", False)):
                        _record_terminal_failed_dir(entry.parent_fid, entry.spec, single_exc)
                        continue
                    local_db_consecutive += 1
                    if local_db_consecutive >= _MAX_CONSECUTIVE_LOCAL_DB_FAILURES:
                        remaining_batch = [
                            (rem_e.parent_fid, rem_e.spec, rem_e.visited_key)
                            for rem_e in pending_entries[entry_idx:]
                        ]
                        if extra_unprocessed:
                            remaining_batch.extend(extra_unprocessed)
                        _restore_in_flight_to_queue(extra_items=remaining_batch)
                        if checkpoint_base_path:
                            saved_state = save_lsdir_scan_checkpoint(
                                int(account_id),
                                str(drive_type or ""),
                                base_path=checkpoint_base_path,
                                signature=checkpoint_signature,
                                pending_queue=_serialize_queue_for_checkpoint(queue),
                                visited_keys=[[k[0], k[1]] for k in visited_paths],
                                scanned_dirs=stats.scanned_dirs,
                                cached_items=stats.cached_items,
                                failed_dirs=stats.failed_dirs,
                            )
                            mark_lsdir_scan_failed(
                                int(account_id),
                                str(drive_type or ""),
                                base_path=checkpoint_base_path,
                                signature=checkpoint_signature,
                                error=str(single_exc),
                                checkpoint=saved_state.get("checkpoint"),
                            )
                        raise DirectoryScanError(
                            str(entry.parent_fid),
                            f"refresh directory failed fid={entry.parent_fid} path={entry.parent_path}: {single_exc}",
                        ) from single_exc
                    requeued = db_requeue_counts.get(entry.visited_key, 0)
                    if requeued < _MAX_LOCAL_DB_REQUEUE_PER_DIR:
                        db_requeue_counts[entry.visited_key] = requeued + 1
                        visited_paths.pop(entry.visited_key, None)
                        queue.append((entry.parent_fid, entry.spec))
                        logger.warning(
                            "lsdir scan local db failure, requeue dir account_id=%s path=%s requeue=%s/%s err=%s",
                            account_id,
                            entry.parent_path,
                            requeued + 1,
                            _MAX_LOCAL_DB_REQUEUE_PER_DIR,
                            single_exc,
                        )
                    else:
                        _record_terminal_failed_dir(entry.parent_fid, entry.spec, single_exc)
            return True

    def _handle_manual_pause() -> ScanStats:
        if len(batch_buffer) > 0:
            try:
                _flush_batch_buffer(force=True)
            except Exception as flush_exc:
                logger.warning("lsdir scan flush before pause failed account_id=%s err=%s", account_id, flush_exc)
        _restore_in_flight_to_queue()
        stats.paused = True
        stats.pending_dirs = len(queue)
        stats.final_rps = round(current_rps, 3)
        saved_state = _persist_checkpoint_if_full()
        if checkpoint_base_path:
            mark_lsdir_scan_paused(
                int(account_id),
                str(drive_type or ""),
                base_path=checkpoint_base_path,
                signature=checkpoint_signature,
                checkpoint=(saved_state.get("checkpoint") if isinstance(saved_state, dict) else None),
            )
        logger.info(
            "lsdir scan safely paused account_id=%s drive_type=%s scanned_dirs=%s pending_dirs=%s cached_items=%s",
            account_id,
            drive_type,
            stats.scanned_dirs,
            stats.pending_dirs,
            stats.cached_items,
        )
        return stats

    while queue or len(batch_buffer) > 0 or (dead_letter_dirs and dead_letter_round < _DEAD_LETTER_RECOVERY_ROUNDS):
        if _is_pause_requested(account_id, cancel_event):
            if dead_letter_dirs:
                for dl_fid, dl_spec, dl_vkey, _dl_err in reversed(dead_letter_dirs):
                    visited_paths.pop(dl_vkey, None)
                    queue.appendleft((dl_fid, dl_spec))
                dead_letter_dirs.clear()
            return _handle_manual_pause()
        if not queue and len(batch_buffer) > 0:
            _flush_batch_buffer(force=True)
            continue
        if not queue and dead_letter_dirs and dead_letter_round < _DEAD_LETTER_RECOVERY_ROUNDS:
            dead_letter_round += 1
            retry_batch = list(dead_letter_dirs)
            dead_letter_dirs.clear()
            cooldown_sec = 0.0 if testing_fast else _DEAD_LETTER_COOLDOWNS[min(dead_letter_round - 1, len(_DEAD_LETTER_COOLDOWNS) - 1)]
            logger.info(
                "lsdir scan end-of-scan dead-letter recovery round=%d/%d dirs=%d cooldown=%.1fs account_id=%s",
                dead_letter_round,
                _DEAD_LETTER_RECOVERY_ROUNDS,
                len(retry_batch),
                cooldown_sec,
                account_id,
            )
            if cooldown_sec > 0.0:
                sleep_end = time.monotonic() + cooldown_sec
                while time.monotonic() < sleep_end:
                    if _is_pause_requested(account_id, cancel_event):
                        for dl_fid, dl_spec, dl_vkey, _dl_err in reversed(retry_batch):
                            visited_paths.pop(dl_vkey, None)
                            queue.appendleft((dl_fid, dl_spec))
                        return _handle_manual_pause()
                    time.sleep(min(0.25, max(0.0, sleep_end - time.monotonic())))
            for dl_fid, dl_spec, dl_vkey, _dl_err in retry_batch:
                visited_paths.pop(dl_vkey, None)
                dead_letter_active_keys.add(dl_vkey)
                queue.append((dl_fid, dl_spec))
            consecutive_failures = 0
            continue

        # 组波拉取：多并发网盘（如天翼 3 并发 / 123 双并发）并行拉取一波，单并发盘（115/夸克/阿里）直接取 1 个零额外线程
        wave: list[tuple[str, TargetPathSpec, tuple[str, bool]]] = []
        wave_cap = 1 if testing_fast else max(1, active_concurrency)
        while queue and len(wave) < wave_cap:
            pfid, sp = queue.popleft()
            vkey = (str(pfid), bool(sp.is_static))
            if vkey in visited_paths:
                continue
            visited_paths[vkey] = None
            wave.append((pfid, sp, vkey))
        if not wave:
            _flush_batch_buffer(force=True)
            continue

        outcomes = fetch_dir_wave(
            wave,
            concurrency=wave_cap,
            adapter=adapter,
            drive_type=drive_type,
            pacer=scan_pacer,
            health_key=health_key,
            acc_write_key=acc_write_key,
            cancel_event=cancel_event,
            is_paused=lambda: _is_pause_requested(account_id, cancel_event),
            extract_items_fn=_extract_listing_items,
            testing_fast=testing_fast,
        )

        # 若波次中任意目录因暂停中断，将未处理目录与 dead_letter_dirs 统一放回队头并安全暂停
        for idx_o, outcome in enumerate(outcomes):
            if outcome.paused:
                rem_extra = [
                    (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                    for rem_o in outcomes[idx_o:]
                ]
                _restore_in_flight_to_queue(extra_items=rem_extra)
                return _handle_manual_pause()

            parent_fid = outcome.parent_fid
            spec = outcome.spec
            visited_key = outcome.visited_key
            parent_path = spec.full_path

            if outcome.aba_stale:
                stats.aba_skipped_dirs += 1
                if parent_path not in aba_dirty_dirs:
                    aba_dirty_dirs.append(parent_path)
                logger.info(
                    "lsdir scan skipped stale ABA overwrite account_id=%s account=%s path=%s",
                    account_id,
                    eff_account_name,
                    parent_path,
                )
                consecutive_failures = 0
                continue

            # 115 `**` 风控目录硬保护：记录失败目录锁死孤儿删除，并触发账号风控冷却
            if outcome.risk_dir_names:
                stats.failed_dirs += len(outcome.risk_dir_names)
                account_health_gatekeeper.record_risk_control(
                    health_key,
                    cooldown_sec=eff_scan.profile.risk_cooldown_sec,
                    reason=f"115_risk_dir:{parent_path}",
                )
                logger.warning(
                    "lsdir scan detected 115 risk-controlled dir names=%s account_id=%s path=%s (orphan prune locked)",
                    outcome.risk_dir_names,
                    account_id,
                    parent_path,
                )

            if outcome.error is None and outcome.raw_items is not None:
                consecutive_failures = 0
                if visited_key in dead_letter_active_keys:
                    dead_letter_active_keys.discard(visited_key)
                    stats.recovered_failed_dirs += 1
                current_rps = scan_pacer.current_rps
                batch_buffer.add(
                    PendingDirPersist(
                        parent_fid=str(parent_fid),
                        parent_path=parent_path,
                        raw_items=outcome.raw_items,
                        scanned_at=outcome.scanned_at or utc_naive_now(),
                        spec=spec,
                        visited_key=visited_key,
                    )
                )
                if batch_buffer.should_flush():
                    sibling_rem = [
                        (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                        for rem_o in outcomes[idx_o + 1 :]
                    ]
                    _flush_batch_buffer(force=True, extra_unprocessed=sibling_rem)
                continue

            # 发生错误：在协调器线程执行结构化错误分类、重试与退避（带 auth 续期锁）
            dir_exc: Exception | None = outcome.error
            is_fatal_auth = False
            auth_reinit_tried = False
            max_attempts = 1 + len(backoffs)
            recovered_items: list[dict[str, Any]] | None = None
            recovered_at = None

            for attempt in range(max_attempts):
                if dir_exc is None:
                    break
                classified = classify_drive_error(dir_exc, drive_type=drive_type)
                if classified.kind == DriveErrorKind.AUTH or _is_fatal_auth_error(dir_exc):
                    if not auth_reinit_tried and callable(getattr(adapter, "init", None)):
                        auth_reinit_tried = True
                        try:
                            from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

                            eff_dt = str(drive_type or "")
                            eff_name = eff_account_name or str(account_name or "")
                            with token_refresh_lock_context(
                                eff_dt,
                                eff_name,
                                wait_seconds=10.0,
                            ) as latest_cfg:
                                lock_timed_out = isinstance(latest_cfg, dict) and bool(latest_cfg.get("__lock_timeout__"))
                                clean_cfg = (
                                    {k: v for k, v in latest_cfg.items() if k != "__lock_timeout__"}
                                    if isinstance(latest_cfg, dict)
                                    else None
                                )
                                AdapterFactory.clear_cache(
                                    drive_type=eff_dt or None,
                                    account_name=eff_name or None,
                                )
                                rebuilt = None
                                if clean_cfg:
                                    rebuilt_cookie = AdapterRegistry.serialize_config(eff_dt, clean_cfg)
                                    rebuilt = AdapterFactory.create_adapter(
                                        eff_dt,
                                        rebuilt_cookie,
                                        config=clean_cfg,
                                        account_name=eff_name,
                                    )
                                if lock_timed_out:
                                    if rebuilt is not None:
                                        adapter = rebuilt
                                else:
                                    if rebuilt is not None:
                                        adapter = rebuilt
                                    if callable(getattr(adapter, "init", None)):
                                        adapter.init()
                            retry_out = fetch_dir_wave(
                                [(parent_fid, spec, visited_key)],
                                concurrency=1,
                                adapter=adapter,
                                drive_type=drive_type,
                                pacer=scan_pacer,
                                health_key=health_key,
                                acc_write_key=acc_write_key,
                                cancel_event=cancel_event,
                                is_paused=lambda: _is_pause_requested(account_id, cancel_event),
                                extract_items_fn=_extract_listing_items,
                                testing_fast=testing_fast,
                            )[0]
                            if retry_out.error is None and retry_out.raw_items is not None:
                                recovered_items = retry_out.raw_items
                                recovered_at = retry_out.scanned_at
                                dir_exc = None
                                break
                            dir_exc = retry_out.error
                            continue
                        except Exception as reinit_exc:
                            logger.warning(
                                "lsdir scan adapter re-init failed account_id=%s path=%s err=%s",
                                account_id,
                                parent_path,
                                reinit_exc,
                            )
                    is_fatal_auth = True
                    break

                if classified.kind == DriveErrorKind.RISK_CONTROL:
                    account_health_gatekeeper.record_risk_control(
                        health_key,
                        cooldown_sec=classified.retry_after or eff_scan.profile.risk_cooldown_sec,
                        reason=str(dir_exc)[:160],
                    )
                    active_concurrency = 1
                    current_rps = scan_pacer.record_rate_limit(
                        retry_after=classified.retry_after,
                        cooldown_floor=eff_scan.profile.rate_limit_cooldown_sec,
                    )
                    stats.rate_limited_events += 1
                    break

                if (
                    classified.kind in (DriveErrorKind.RATE_LIMIT, DriveErrorKind.TRANSIENT)
                    or _is_rate_limit_or_transient_error(dir_exc)
                ) and attempt < len(backoffs):
                    stats.rate_limited_events += 1
                    # 遇限流自动降回单并发 + AIMD 折半降速，保护账号不封
                    if classified.kind == DriveErrorKind.RATE_LIMIT:
                        active_concurrency = 1
                        account_health_gatekeeper.record_rate_limit(
                            health_key,
                            cooldown_sec=classified.retry_after or eff_scan.profile.rate_limit_cooldown_sec,
                            reason=str(dir_exc)[:160],
                        )
                    current_rps = scan_pacer.record_rate_limit(
                        retry_after=classified.retry_after,
                        cooldown_floor=0.0 if testing_fast else 3.0,
                    )
                    stats.final_rps = round(current_rps, 3)
                    delay = (
                        classified.retry_after
                        if (not testing_fast and classified.retry_after is not None and classified.retry_after <= 60.0)
                        else backoffs[attempt] * (1.0 if testing_fast else random.uniform(0.85, 1.15))
                    )
                    logger.warning(
                        "lsdir scan rate-limited/transient account_id=%s drive_type=%s path=%s attempt=%s/%s next_rps=%.2f sleep=%.2fs err=%s",
                        account_id,
                        drive_type,
                        parent_path,
                        attempt + 1,
                        max_attempts,
                        current_rps,
                        delay,
                        dir_exc,
                    )
                    sleep_end = time.monotonic() + delay
                    while time.monotonic() < sleep_end:
                        if _is_pause_requested(account_id, cancel_event):
                            rem_extra = [
                                (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                                for rem_o in outcomes[idx_o:]
                            ]
                            _restore_in_flight_to_queue(extra_items=rem_extra)
                            return _handle_manual_pause()
                        time.sleep(min(0.2, max(0.0, sleep_end - time.monotonic())))
                    retry_out = fetch_dir_wave(
                        [(parent_fid, spec, visited_key)],
                        concurrency=1,
                        adapter=adapter,
                        drive_type=drive_type,
                        pacer=scan_pacer,
                        health_key=health_key,
                        acc_write_key=acc_write_key,
                        cancel_event=cancel_event,
                        is_paused=lambda: _is_pause_requested(account_id, cancel_event),
                        extract_items_fn=_extract_listing_items,
                        testing_fast=testing_fast,
                    )[0]
                    if retry_out.paused:
                        rem_extra = [
                            (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                            for rem_o in outcomes[idx_o:]
                        ]
                        _restore_in_flight_to_queue(extra_items=rem_extra)
                        return _handle_manual_pause()
                    if retry_out.error is None and retry_out.raw_items is not None:
                        recovered_items = retry_out.raw_items
                        recovered_at = retry_out.scanned_at
                        dir_exc = None
                        break
                    dir_exc = retry_out.error
                    continue
                break

            if dir_exc is None and recovered_items is not None:
                consecutive_failures = 0
                if visited_key in dead_letter_active_keys:
                    dead_letter_active_keys.discard(visited_key)
                    stats.recovered_failed_dirs += 1
                batch_buffer.add(
                    PendingDirPersist(
                        parent_fid=str(parent_fid),
                        parent_path=parent_path,
                        raw_items=recovered_items,
                        scanned_at=recovered_at or utc_naive_now(),
                        spec=spec,
                        visited_key=visited_key,
                    )
                )
                if batch_buffer.should_flush():
                    sibling_rem = [
                        (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                        for rem_o in outcomes[idx_o + 1 :]
                    ]
                    _flush_batch_buffer(force=True, extra_unprocessed=sibling_rem)
                continue

            if dir_exc is not None:
                # 先把前面已拉到的健康批次落库，再做中止/跳过判断
                if len(batch_buffer) > 0:
                    sibling_rem_err = [
                        (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                        for rem_o in outcomes[idx_o:]
                    ]
                    _flush_batch_buffer(force=True, extra_unprocessed=sibling_rem_err)
                consecutive_failures += 1
                is_root_first_fail = (
                    stats.scanned_dirs == 0
                    and len(queue) == 0
                    and not resumed_lsdir_base
                )
                must_abort = (
                    is_fatal_auth
                    or consecutive_failures >= _MAX_CONSECUTIVE_DIR_FAILURES
                    or is_root_first_fail
                )
                if must_abort:
                    rem_extra = [
                        (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                        for rem_o in outcomes[idx_o:]
                    ]
                    _restore_in_flight_to_queue(extra_items=rem_extra)
                    if checkpoint_base_path:
                        saved_state = save_lsdir_scan_checkpoint(
                            int(account_id),
                            str(drive_type or ""),
                            base_path=checkpoint_base_path,
                            signature=checkpoint_signature,
                            pending_queue=_serialize_queue_for_checkpoint(queue),
                            visited_keys=[[k[0], k[1]] for k in visited_paths],
                            scanned_dirs=stats.scanned_dirs,
                            cached_items=stats.cached_items,
                            failed_dirs=stats.failed_dirs,
                        )
                        mark_lsdir_scan_failed(
                            int(account_id),
                            str(drive_type or ""),
                            base_path=checkpoint_base_path,
                            signature=checkpoint_signature,
                            error=str(dir_exc),
                            checkpoint=saved_state.get("checkpoint"),
                        )
                    if spec.is_static:
                        mark_static_scan_failed(
                            int(account_id),
                            str(drive_type or ""),
                            static_path=spec.full_path,
                            signature=str(static_signature or "") or None,
                            error=str(dir_exc),
                        )
                    raise DirectoryScanError(
                        str(parent_fid),
                        f"refresh directory failed fid={parent_fid} path={parent_path}: {dir_exc}",
                    ) from dir_exc

                if dead_letter_round < _DEAD_LETTER_RECOVERY_ROUNDS:
                    dead_letter_dirs.append((str(parent_fid), spec, visited_key, str(dir_exc)))
                    logger.warning(
                        "lsdir scan queued failed dir for end-of-scan recovery account_id=%s drive_type=%s fid=%s path=%s pending_recovery=%s consecutive=%s err=%s",
                        account_id,
                        drive_type,
                        parent_fid,
                        parent_path,
                        len(dead_letter_dirs),
                        consecutive_failures,
                        dir_exc,
                    )
                else:
                    _record_terminal_failed_dir(str(parent_fid), spec, dir_exc)

    if len(batch_buffer) > 0:
        _flush_batch_buffer(force=True)

    # 若经两轮回炉后仍有顽固遗漏目录，将其单独保存为精准断点队列（下次一键仅补扫这些遗漏目录，无需重扫全盘）
    terminal_failed_checkpoint: dict[str, Any] | None = None
    if final_failed_queue and checkpoint_base_path:
        saved_failed = save_lsdir_scan_checkpoint(
            int(account_id),
            str(drive_type or ""),
            base_path=checkpoint_base_path,
            signature=checkpoint_signature,
            pending_queue=_serialize_queue_for_checkpoint(final_failed_queue),
            visited_keys=[[k[0], k[1]] for k in visited_paths],
            scanned_dirs=stats.scanned_dirs,
            cached_items=stats.cached_items,
            failed_dirs=stats.failed_dirs,
        )
        if isinstance(saved_failed, dict):
            terminal_failed_checkpoint = saved_failed.get("checkpoint")
        stats.pending_dirs = len(final_failed_queue)
    else:
        stats.pending_dirs = 0

    stats.final_rps = round(current_rps, 3)
    if aba_dirty_dirs:
        # P1-3 (M-11): 避免把全路径误传为 relative_dir_paths 拼出双前缀死路径；统一以 savepath="/" + 去前导 "/" 相对路径补刷
        clean_aba = [_normalize_parent_path(p) for p in aba_dirty_dirs[:32] if str(p or "").strip()]
        has_root = "/" in clean_aba
        rel_aba = [p.lstrip("/") for p in clean_aba if p != "/"]
        with _running_accounts_lock:
            q = _pending_targeted_scans.setdefault(int(account_id), [])
            if len(q) < 16:
                q.append(
                    {
                        "source": "aba_dirty_rescan",
                        "savepath": "/",
                        "relative_dir_paths": rel_aba if rel_aba else None,
                        "recursive_savepath": has_root,
                        "allow_static_path_rescan": False,
                        "include_static_base": False,
                    }
                )
    if stats.paused:
        paused_base = (
            checkpoint_base_path
            or (lsdir_targets[0].full_path if lsdir_targets else (static_targets[0].full_path if static_targets else "/"))
        )
        mark_lsdir_scan_paused(
            int(account_id),
            str(drive_type or ""),
            base_path=paused_base,
            signature=checkpoint_signature,
        )
        return stats
    for spec in static_targets:
        if stats.failed_dirs == 0:
            mark_static_scan_completed(
                int(account_id),
                str(drive_type or ""),
                static_path=spec.full_path,
                signature=str(static_signature or "") or None,
            )
            if not lsdir_targets and checkpoint_base_path == spec.full_path:
                mark_lsdir_scan_completed(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=spec.full_path,
                    signature=checkpoint_signature,
                )
        else:
            mark_static_scan_failed(
                int(account_id),
                str(drive_type or ""),
                static_path=spec.full_path,
                signature=str(static_signature or "") or None,
                error=f"partial_scan_failed_dirs={stats.failed_dirs}",
            )
    for spec in lsdir_targets:
        if stats.failed_dirs == 0:
            mark_lsdir_scan_completed(
                int(account_id),
                str(drive_type or ""),
                base_path=spec.full_path,
                signature=str(lsdir_signature or "") or None,
            )
        else:
            mark_lsdir_scan_failed(
                int(account_id),
                str(drive_type or ""),
                base_path=spec.full_path,
                signature=str(lsdir_signature or "") or None,
                error=f"partial_scan_failed_dirs={stats.failed_dirs}",
                checkpoint=terminal_failed_checkpoint,
            )
    if fallback_tracked_recursive and checkpoint_base_path:
        if stats.failed_dirs == 0:
            mark_lsdir_scan_completed(
                int(account_id),
                str(drive_type or ""),
                base_path=checkpoint_base_path,
                signature=checkpoint_signature,
            )
        else:
            mark_lsdir_scan_failed(
                int(account_id),
                str(drive_type or ""),
                base_path=checkpoint_base_path,
                signature=checkpoint_signature,
                error=f"partial_scan_failed_dirs={stats.failed_dirs}",
                checkpoint=terminal_failed_checkpoint,
            )

    # M-17: 扫盘完成后主动失效本账号 STRM 预览媒体计数缓存（清掉扫盘期 is_approx 近似值）
    try:
        from app.services.dl302_strm_parts.preview import invalidate_account_media_count_cache

        invalidate_account_media_count_cache(int(account_id))
    except Exception as inv_exc:
        logger.debug("invalidate account media count cache skipped account_id=%s err=%s", account_id, inv_exc)

    return stats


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


def _resolve_dir_fid(adapter, dir_path: str) -> str | None:
    normalized_path = _normalize_parent_path(dir_path)
    if normalized_path == "/":
        return "0"
    try:
        fid_list = adapter.get_fids([normalized_path]) or []
    except Exception as exc:
        logger.debug("resolve dir fid failed path=%s err=%s", normalized_path, exc)
        return None
    match = None
    for item in fid_list:
        item_path = item.get("file_path") or item.get("path") or item.get("filePath")
        if _normalize_parent_path(item_path) == normalized_path:
            match = item
            break
    if match is None and fid_list:
        match = fid_list[0]
    fid = match.get("fid") if isinstance(match, dict) else None
    return str(fid).strip() if fid else None


def _extract_listing_items(action: str, resp: Any) -> list[dict[str, Any]]:
    if not isinstance(resp, dict):
        raise RuntimeError(f"{action} invalid response type: {type(resp).__name__}")
    status = resp.get("status")
    if status is not None and status not in (200, "200"):
        raise RuntimeError(f"{action} status={status} message={resp.get('message') or ''}")
    code = resp.get("code")
    if code is not None and code not in (0, "0"):
        raise RuntimeError(f"{action} code={code} message={resp.get('message') or ''}")
    data = resp.get("data") or {}
    items = data.get("list") or []
    if not isinstance(items, list):
        raise RuntimeError(f"{action} invalid list payload")
    return [item for item in items if isinstance(item, dict)]


def _trigger_dl302_strm_after_scan(*, db, source: str, prune_orphans: bool = True) -> None:
    try:
        result = maybe_auto_generate_dl302_strm(db, source=source, prune_orphans=prune_orphans)
        if result:
            logger.info(
                "dl302 strm auto generation finished source=%s prune_orphans=%s mode=%s total=%s added=%s updated=%s removed=%s unchanged=%s dirs=%s skipped_accounts=%s",
                source,
                bool(prune_orphans),
                result.get("mode"),
                result.get("generated_files"),
                result.get("added_files"),
                result.get("updated_files"),
                result.get("removed_files"),
                result.get("unchanged_files"),
                result.get("generated_dirs"),
                result.get("skipped_accounts"),
            )
    except Exception:
        logger.exception("dl302 strm auto generation failed source=%s", source)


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
) -> dict[str, Any]:
    """P1-3 (M-14): 通过 BackgroundJobManager 提交后台异步批量刷新作业（含 dedup_key 去重、终态淘汰与优雅停机）。"""
    import hashlib
    import json as _json
    from app.services.background_jobs import background_job_manager

    sig_payload = [
        (int(aid), sorted(str(p) for p in paths))
        for aid, _name, paths in sorted(plan, key=lambda x: int(x[0]))
    ]
    dedup_raw = _json.dumps({"plan": sig_payload, "rescan_static": bool(rescan_static)}, ensure_ascii=False, sort_keys=True)
    dedup_key = "lsdir_batch:" + hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()[:16]

    def _runner(ctx: Any) -> list[dict[str, Any]]:
        return execute_batch_lsdir_cache_refresh_plan(
            list(plan),
            rescan_static=bool(rescan_static),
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
