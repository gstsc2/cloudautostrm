"""v2.45.6 第十二区 #5：后端统一智能缓存新鲜度协调器（与 account_write_coordinator 孪生配合）。

将分散在文件管理、目录树弹窗、整理、搬运、同步、回收站、302 播放与 STRM/CAS 间的缓存刷新决策收口：
1. `ensure_fresh(db, account, path, *, intent, force=False, ...)`：
   - `dir_picker`：当前单层距上次刷新超过 45s 自动同步单层快刷（Single-Flight 合并，仅 1 次 API）；
   - `browse`：缓存空或 force 同步拉；超冷热软 TTL 且无活跃写锁时先秒返缓存 + 后台 Single-Flight 静默刷新；
   - `pre_write`：写前核验不盲信旧缓存，单飞预热最新单层；
   - `strm_sync` / `cas`：等活跃写锁释放并先消化脏目录，无脏标记 0 网盘请求直读缓存。
2. `notify_mutation(...)` / `track_mutation(...)`（强绑 `try...finally`）：
   - 单点精准写（`write_through_done=True`）：推进 write_epoch + 按 `(drive_type, account_name)` 精准失效适配器缓存（0 额外请求）；
   - 批量结构写（`write_through_done=False`）：写入脏目录集合并父子自动向上合并 → 写锁释放后防抖合并单次定向补刷。
3. `report_cache_miss_and_heal(...)`：
   - `/dl2/` 播放或文件操作撞到外部云盘 App 改名/移动/删除导致的 `FILE_NOT_FOUND / fid 失效` 时，
     绕过普通 15s 冷却（保留 3s 防循环护栏）对该单层目录执行 1 次受控急诊快刷并统计 `self_heal_hits`。
4. `probe_parent_mtime_changed(...)`：
   - 可选父目录 `mtime` 轻探针：记录顶层目录上次修改时间戳/指纹，仅发生变动时才钻入对应子目录。
5. `snapshot_coordinator_stats()`：
   - 供 `/api/diagnostics/status` 输出 `pending_dirty_dirs`、`inflight_refreshes`、`coalesced_count`、`self_heal_hits`。
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import IntEnum
import logging
from app.core.net_safety import scrub_sensitive_text
import threading
import time
from typing import Any, Callable, Iterator

from app.services.account_write_coordinator import (
    find_overlapping_active_writes,
    get_write_epoch,
    mark_account_write_epoch,
    normalize_account_key,
    paths_overlap,
    wait_until_writes_clear,
)

logger = logging.getLogger(__name__)

DIR_PICKER_TTL_SECONDS = 45.0
DEFAULT_COOLDOWN_SECONDS = 15.0
SELF_HEAL_MIN_INTERVAL_SECONDS = 3.0
DEFAULT_DEBOUNCE_SECONDS = 6.0
MAX_PATH_TRACKING_ENTRIES = 4096
MAX_DIRTY_DRAIN_RETRIES = 3
_BG_REFRESH_MAX_WORKERS = 4


def _norm_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text == "/":
        return "/"
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    text = text.rstrip("/")
    return text or "/"


def _account_meta(account: Any) -> tuple[int, str, str]:
    if isinstance(account, dict):
        acc_id = int(account.get("id") or account.get("account_id") or 0)
        acc_name = str(account.get("name") or account.get("account_name") or "").strip()
        drive_type = str(account.get("drive_type") or "").strip()
        return acc_id, acc_name, drive_type
    acc_id = int(getattr(account, "id", 0) or 0)
    acc_name = str(getattr(account, "name", "") or "").strip()
    drive_type = str(getattr(account, "drive_type", "") or "").strip()
    return acc_id, acc_name, drive_type


def coalesce_dirty_paths(paths: list[str] | set[str] | tuple[str, ...]) -> list[str]:
    """父子目录重叠自动向上合并：若同时存在 `/a` 与 `/a/b`，仅保留祖先 `/a` 避免重复扫盘。"""
    cleaned = sorted({_norm_path(p) for p in paths if str(p or "").strip()}, key=lambda s: (len(s), s))
    if not cleaned:
        return []
    # 根目录只刷新一层，不能吞掉显式指定的子目录；其他父目录会递归补刷。
    merged: list[str] = []
    for cand in cleaned:
        if any(parent != "/" and cand.startswith(parent + "/") for parent in merged):
            continue
        merged.append(cand)
    return merged


@dataclass
class FreshnessDecision:
    action: str  # "use_cache" | "sync_refreshed" | "bg_refresh_queued" | "coalesced" | "cooldown_skip" | "drained_dirty"
    path: str
    intent: str
    refreshed: bool = False
    coalesced: bool = False
    write_epoch: int = 0
    result: Any = None
    dirty_paths_drained: list[str] = field(default_factory=list)


_LOCK = threading.Lock()
_INFLIGHT: dict[tuple[int, str], tuple[threading.Event, dict[str, Any]]] = {}
_BG_INFLIGHT: set[tuple[int, str]] = set()
_LAST_REFRESH_AT: OrderedDict[tuple[int, str], float] = OrderedDict()
_LAST_HEAL_AT: OrderedDict[tuple[int, str], float] = OrderedDict()
_PARENT_MTIME_TOKENS: OrderedDict[tuple[int, str], str] = OrderedDict()
_DRAINING: dict[int, dict[str, int]] = {}
_QUARANTINED: OrderedDict[tuple[int, str], float] = OrderedDict()
_QUARANTINE_TTL = 3600.0
_DELETED_PARENTS: set[tuple[int, str]] = set()
_DIRTY_DIRS: dict[int, set[str]] = {}
_DIRTY_RETRY_COUNTS: dict[tuple[int, str], int] = {}
_DIRTY_ACCOUNT_META: dict[int, tuple[str, str]] = {}
_DEBOUNCE_TIMERS: dict[int, threading.Timer] = {}

_STATS: dict[str, int] = {
    "coalesced_count": 0,
    "self_heal_hits": 0,
    "cooldown_skips": 0,
    "dirty_flushes": 0,
    "adapter_cache_invalidations": 0,
    "single_flight_timeouts": 0,
    "dirty_drain_retries": 0,
    "change_events_emitted": 0,
    "monitor_wakeups": 0,
    "p0_preemptions": 0,
    "priority_dispatches": 0,
}


class CachePriority(IntEnum):
    """v2.66.0 单账号 4 级缓存调度优先级（数值越小优先级越高）。"""

    P0_EMERGENCY_302 = 0       # 302 单层急诊写透 / 播放撞错自愈
    P1_REALTIME_WRITETHROUGH = 1  # 115 生活事件增量 / 站内精准写透
    P2_DIRTY_DIR_COALESCED = 2    # 脏目录父子合并定向刷
    P3_STATIC_OR_FULL_SCAN = 3    # 静态探针 / 定时全量扫


_SCAN_DOMAIN_LOCK = threading.Lock()
_ACCOUNT_SCAN_LOCKS: dict[int, threading.Lock] = {}
_ACCOUNT_SCAN_OWNER: dict[int, tuple[str, int]] = {}
_P0_PENDING_COUNTS: dict[int, int] = {}
_P0_COND = threading.Condition(_SCAN_DOMAIN_LOCK)


def _get_account_scan_lock(account_id: int) -> threading.Lock:
    aid = int(account_id)
    with _SCAN_DOMAIN_LOCK:
        lk = _ACCOUNT_SCAN_LOCKS.get(aid)
        if lk is None:
            lk = threading.Lock()
            _ACCOUNT_SCAN_LOCKS[aid] = lk
        return lk


def is_p0_yield_requested(account_id: int) -> bool:
    """检查该账号是否有 P0 302 急诊正在等待插队。"""
    with _SCAN_DOMAIN_LOCK:
        return int(_P0_PENDING_COUNTS.get(int(account_id), 0)) > 0


def yield_if_p0_waiting(account_id: int, *, max_wait_s: float = 3.0) -> bool:
    """全量扫 / 长扫在页间主动让步，允许 P0 302 急诊插队完成单层快刷。"""
    aid = int(account_id)
    with _P0_COND:
        if int(_P0_PENDING_COUNTS.get(aid, 0)) <= 0:
            return False
        deadline = time.monotonic() + max(0.05, float(max_wait_s))
        while int(_P0_PENDING_COUNTS.get(aid, 0)) > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            _P0_COND.wait(timeout=min(0.25, rem))
        return True


@contextmanager
def acquire_account_scan_domain(
    account_id: int,
    *,
    owner: str,
    priority: CachePriority | int = CachePriority.P1_REALTIME_WRITETHROUGH,
    blocking: bool = False,
    timeout_s: float = 0.0,
) -> Iterator[bool]:
    """统一 delta_115 与全量扫的账号级互斥锁域，同时支持 P0 急诊插队标记。"""
    aid = int(account_id)
    prio = int(priority)
    lk = _get_account_scan_lock(aid)
    if blocking and timeout_s > 0:
        acquired = lk.acquire(timeout=float(timeout_s))
    else:
        acquired = lk.acquire(blocking=bool(blocking))
    if not acquired:
        yield False
        return
    with _SCAN_DOMAIN_LOCK:
        _ACCOUNT_SCAN_OWNER[aid] = (str(owner or "unknown"), prio)
        _STATS["priority_dispatches"] += 1
    try:
        yield True
    finally:
        with _SCAN_DOMAIN_LOCK:
            _ACCOUNT_SCAN_OWNER.pop(aid, None)
        lk.release()


def schedule_account_cache_op(
    account_id: int,
    path: str,
    fn: Callable[[], Any],
    *,
    priority: CachePriority | int = CachePriority.P2_DIRTY_DIR_COALESCED,
    bypass_cooldown: bool = False,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
) -> tuple[Any, bool, bool, bool]:
    """按 4 级优先级调度单账号单路径缓存操作，同 `(account_id, path)` 自动 SingleFlight 复用。"""
    aid = int(account_id)
    prio = int(priority)
    norm = _norm_path(path)
    is_p0 = prio <= int(CachePriority.P0_EMERGENCY_302)
    if is_p0:
        with _P0_COND:
            _P0_PENDING_COUNTS[aid] = int(_P0_PENDING_COUNTS.get(aid, 0)) + 1
        with _LOCK:
            _STATS["p0_preemptions"] += 1
            _STATS["priority_dispatches"] += 1
    else:
        with _LOCK:
            _STATS["priority_dispatches"] += 1
    try:
        return _run_single_flight(
            aid,
            norm,
            fn,
            bypass_cooldown=bool(bypass_cooldown or is_p0),
            cooldown_seconds=0.0 if is_p0 else float(cooldown_seconds),
        )
    finally:
        if is_p0:
            with _P0_COND:
                cur = int(_P0_PENDING_COUNTS.get(aid, 0)) - 1
                if cur <= 0:
                    _P0_PENDING_COUNTS.pop(aid, None)
                else:
                    _P0_PENDING_COUNTS[aid] = cur
                _P0_COND.notify_all()

# v2.50.0: 统一变更事件数据结构（所有站内写、115 生活事件、本地 watchdog 均归口此契约）
@dataclass(slots=True)
class ChangeEvent:
    account_id: int = 0
    account_name: str = ""
    drive_type: str = ""
    affected_paths: list[str] = field(default_factory=list)
    source: str = "coordinator.mutation"
    write_through_done: bool = False
    invalidate_adapter_cache: bool = True
    wake_monitor: bool = True
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS


_MONITOR_WAKEUP_IGNORED_PREFIXES = (
    "monitor_organize",
    "library_repair", "library_dedup:",
    "variety_renumber",
    "redundant_",
    "manual_organize",
    "offline_ad_filter",
    "offline_download:submit",
    "strm_",
)

_DIRTY_DRAIN_HANDLER: Callable[[int, list[str], str], Any] | None = None


def _lru_set(store: OrderedDict[Any, Any], key: Any, value: Any, *, max_size: int = MAX_PATH_TRACKING_ENTRIES) -> None:
    """在持锁状态下写入有界 LRU 字典，防止 PB 级多路径场景内存无界增长。"""
    if key in store:
        store.move_to_end(key)
    store[key] = value
    while len(store) > max_size:
        store.popitem(last=False)


def shutdown_coordinator() -> None:
    """P1-3 (M-16): 优雅停机钩子——取消全部防抖定时器并协同关闭下游执行器。"""
    with _LOCK:
        timers = list(_DEBOUNCE_TIMERS.values())
        _DEBOUNCE_TIMERS.clear()
        _BG_INFLIGHT.clear()
    for timer in timers:
        try:
            timer.cancel()
        except Exception as exc:
            logger.debug("cancel debounce timer on shutdown ignored: %s", exc)
    # v2.50.0: 统一变更中枢协同关闭站内直推执行器与本地监听执行器（幂等容错）
    try:
        from app.services.monitor_organize.internal_hook import shutdown_internal_hook

        shutdown_internal_hook(wait=False)
    except Exception as exc:
        logger.debug("shutdown internal_hook via hub ignored: %s", exc)
    try:
        from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

        local_monitor_watch_manager.stop(shutdown_executor=True)
    except Exception as exc:
        logger.debug("shutdown local_watcher via hub ignored: %s", exc)


def register_dirty_drain_handler(handler: Callable[[int, list[str], str], Any] | None) -> None:
    """注册自定义脏目录补刷处理器（默认回退至 drive_account_lsdir_scan.refresh_drive_account_lsdir_paths）。"""
    global _DIRTY_DRAIN_HANDLER
    with _LOCK:
        _DIRTY_DRAIN_HANDLER = handler


def reset_coordinator_state() -> None:
    """仅供单元测试重置协调器进程内状态。"""
    global _DIRTY_DRAIN_HANDLER
    with _LOCK:
        _DIRTY_DRAIN_HANDLER = None
        for timer in _DEBOUNCE_TIMERS.values():
            try:
                timer.cancel()
            except Exception as exc:
                logger.debug("cancel debounce timer on reset ignored: %s", exc)
        _DEBOUNCE_TIMERS.clear()
        _INFLIGHT.clear()
        _BG_INFLIGHT.clear()
        _LAST_REFRESH_AT.clear()
        _LAST_HEAL_AT.clear()
        _PARENT_MTIME_TOKENS.clear()
        _DIRTY_DIRS.clear()
        _DRAINING.clear()
        _QUARANTINED.clear()
        _DELETED_PARENTS.clear()
        _DIRTY_RETRY_COUNTS.clear()
        _DIRTY_ACCOUNT_META.clear()
        for key in _STATS:
            _STATS[key] = 0
    with _P0_COND:
        _P0_PENDING_COUNTS.clear()
        _ACCOUNT_SCAN_OWNER.clear()
        _P0_COND.notify_all()
    try:
        from app.services.monitor_organize.internal_hook import reset_internal_hook_state

        reset_internal_hook_state()
    except Exception as exc:
        logger.debug("reset internal_hook via hub ignored: %s", exc)


def _expire_quarantine():
    now = time.monotonic()
    while _QUARANTINED and next(iter(_QUARANTINED.values())) <= now:
        _QUARANTINED.popitem(last=False)


def _requeue_failed_dirty_paths(account_id: int, failed_paths: list[str], source: str) -> None:
    """P1-3 (M-13): 脏目录补刷失败时限次退避重入队，避免短暂限流直接丢刷。"""
    if not failed_paths or account_id <= 0:
        return
    to_retry: list[str] = []
    max_attempt = 1
    with _LOCK:
        for p in failed_paths:
            np = _norm_path(p)
            cnt = int(_DIRTY_RETRY_COUNTS.get((account_id, np), 0)) + 1
            if cnt <= MAX_DIRTY_DRAIN_RETRIES:
                _DIRTY_RETRY_COUNTS[(account_id, np)] = cnt
                to_retry.append(np)
                if cnt > max_attempt:
                    max_attempt = cnt
            else:
                key = (account_id, np)
                _DIRTY_RETRY_COUNTS.pop(key, None)
                _DELETED_PARENTS.discard(key)
                _expire_quarantine()
                _lru_set(_QUARANTINED, key, time.monotonic() + _QUARANTINE_TTL, max_size=512)
                logger.warning("cache_freshness dirty drain reached max retries account_id=%s path=%s", account_id, np)
        if not to_retry:
            return
        bucket = _DIRTY_DIRS.setdefault(account_id, set())
        bucket.update(to_retry)
        _DIRTY_DIRS[account_id] = set(coalesce_dirty_paths(bucket))
        _STATS["dirty_drain_retries"] += len(to_retry)
        existing_t = _DEBOUNCE_TIMERS.get(account_id)
        if existing_t is None or not existing_t.is_alive():
            delay = min(60.0, DEFAULT_DEBOUNCE_SECONDS * (2 ** (max_attempt - 1)))
            timer = threading.Timer(delay, flush_dirty_dirs_now, kwargs={"account_id": account_id, "source": source})
            timer.daemon = True
            _DEBOUNCE_TIMERS[account_id] = timer
            timer.start()


def has_pending_dirty_dirs(account_id: int, path: str = "/") -> bool:
    with _LOCK:
        _expire_quarantine()
        return any(paths_overlap(p, path) for bucket in (_DRAINING, _DIRTY_DIRS)
                   for p in bucket.get(account_id, ()))


def _default_dirty_drain(account_id: int, paths: list[str], source: str) -> list[str]:
    from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths

    failed_paths: list[str] = []
    for p in paths:
        try:
            with _LOCK:
                deleted = (account_id, _norm_path(p)) in _DELETED_PARENTS
            stats = refresh_drive_account_lsdir_paths(
                int(account_id),
                savepath=p,
                relative_dir_paths=None,
                source="sync_executor:delete_source" if deleted else source,
                recursive_savepath=(p != "/"),
                # v2.66.0: 业务显式脏目录自动透传 allow_static_path_rescan=True，彻底修复静态大库脏目录被静默丢弃 Bug
                allow_static_path_rescan=True,
                include_static_base=False,
                wait_if_busy=True,
                max_wait_seconds=15.0,
                trigger_strm=False,
            )
            from app.services.drive_account_lsdir_scan import scan_is_complete
            if _norm_path(p) in getattr(stats, "missing_roots", ()):
                continue
            if not stats or not scan_is_complete(stats) or not getattr(stats, "scanned_dirs", 0):
                failed_paths.append(p)
                continue
            with _LOCK:
                _DIRTY_RETRY_COUNTS.pop((int(account_id), _norm_path(p)), None)
        except Exception as exc:
            if getattr(getattr(exc, "response", exc), "status_code", None) == 404:
                continue
            logger.warning("cache_freshness dirty drain failed account_id=%s path=%s err=%s", account_id, p, scrub_sensitive_text(str(exc)))
            failed_paths.append(p)
    return [p for p in paths if p not in failed_paths]


def _invalidate_process_adapter_cache(*, drive_type: str, account_name: str) -> int:
    """按真实签名精确失效进程内适配器实例缓存（绝不传位置参数或误清无关账号）。"""
    dt = str(drive_type or "").strip()
    an = str(account_name or "").strip()
    if not dt and not an:
        return 0
    try:
        from app.extensions.adapters.adapter_factory import AdapterFactory

        removed = int(
            AdapterFactory.clear_cache(
                drive_type=dt or None,
                account_name=an or None,
            )
            or 0
        )
        if removed > 0:
            with _LOCK:
                _STATS["adapter_cache_invalidations"] += removed
        return removed
    except Exception as exc:
        logger.debug(
            "cache_freshness adapter cache clear skipped drive_type=%s account=%s err=%s",
            dt,
            an,
            exc,
        )
        return 0


def _refresh_failed(result: Any) -> bool:
    get = result.get if isinstance(result, dict) else lambda k: getattr(result, k, None)
    return result is False or get("ok") is False or any(get(k) for k in (
        "failed_dirs", "cliff_frozen_dirs", "aba_skipped_dirs", "protocol_drift_events", "paused"
    ))


def _run_single_flight(
    account_id: int,
    norm_path: str,
    fn: Callable[[], Any],
    *,
    bypass_cooldown: bool = False,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    wait_timeout_seconds: float = 30.0,
) -> tuple[Any, bool, bool, bool]:
    """Single-Flight 并发合并：同账号同目录并发 N 路合并为 1 次上游刷新。
    返回 (result, was_coalesced, skipped_by_cooldown, timed_out)。
    """
    key = (int(account_id), norm_path)
    now_mono = time.monotonic()
    is_leader = False
    ev: threading.Event | None = None
    box: dict[str, Any] | None = None

    with _LOCK:
        existing = _INFLIGHT.get(key)
        if existing is not None:
            ev, box = existing
            _STATS["coalesced_count"] += 1
        else:
            if not bypass_cooldown and cooldown_seconds > 0:
                last_t = _LAST_REFRESH_AT.get(key, 0.0)
                if last_t > 0.0 and (now_mono - last_t) < cooldown_seconds:
                    _STATS["cooldown_skips"] += 1
                    return None, False, True, False
            ev = threading.Event()
            box = {}
            _INFLIGHT[key] = (ev, box)
            is_leader = True

    if not is_leader and ev is not None and box is not None:
        finished = ev.wait(timeout=max(0.05, float(wait_timeout_seconds)))
        if not finished:
            with _LOCK:
                _STATS["single_flight_timeouts"] += 1
            return None, False, False, True
        with _LOCK:
            err = box.get("error")
            has_err = "error" in box
            val = box.get("result")
        if has_err and err is not None:
            raise err
        return val, True, False, False

    try:
        res = fn()
        with _LOCK:
            if not _refresh_failed(res):
                _lru_set(_LAST_REFRESH_AT, key, time.monotonic())
            if box is not None:
                box["result"] = res
        return res, False, False, False
    except Exception as exc:
        with _LOCK:
            if box is not None:
                box["error"] = exc
        raise
    finally:
        if is_leader:
            with _LOCK:
                _INFLIGHT.pop(key, None)
            if ev is not None:
                ev.set()


def ensure_fresh(
    db: Any,
    account: Any,
    path: str,
    *,
    intent: str = "browse",
    force: bool = False,
    cache_age_seconds: float | None = None,
    soft_ttl_seconds: float = 600.0,
    cache_empty: bool = False,
    refresh_fn: Callable[[], Any] | None = None,
    cooldown_seconds: float | None = None,
    dir_picker_ttl_seconds: float | None = None,
) -> FreshnessDecision:
    """操作前统一新鲜度决策原语（v2.49.0：自动按盘型 Profile 适配刷新冷却与选目录 TTL）。"""
    _ = db
    acc_id, acc_name, drive_type = _account_meta(account)
    norm = _norm_path(path)
    eff_intent = str(intent or "browse").strip().lower()
    acc_key = normalize_account_key(acc_name) if acc_name else f"cloud:id:{acc_id}"
    epoch = get_write_epoch(acc_key, norm)

    eff_cooldown = DEFAULT_COOLDOWN_SECONDS
    eff_dir_picker_ttl = DIR_PICKER_TTL_SECONDS
    if drive_type:
        from app.services.lsdir_engine.profiles import get_drive_scan_profile

        prof = get_drive_scan_profile(drive_type)
        eff_cooldown = float(prof.browse_min_refresh_interval_sec)
        eff_dir_picker_ttl = float(prof.browse_dir_picker_ttl_sec)
    if cooldown_seconds is not None:
        eff_cooldown = max(0.0, float(cooldown_seconds))
    if dir_picker_ttl_seconds is not None:
        eff_dir_picker_ttl = max(0.0, float(dir_picker_ttl_seconds))

    # 1. 下游衍生消费（strm_sync / cas）：先等活跃写锁释放，再消化脏目录；无脏标记 0 请求直读缓存
    if eff_intent in {"strm_sync", "cas"}:
        if acc_name and not wait_until_writes_clear(acc_key, paths=norm, timeout_seconds=15.0):
            return FreshnessDecision(action="write_timeout", path=norm, intent=eff_intent, write_epoch=epoch)
        drained = flush_dirty_dirs_now(acc_id, path_filter=norm, source=f"coordinator.{eff_intent}")
        if has_pending_dirty_dirs(acc_id, norm):
            return FreshnessDecision(action="drain_failed", path=norm, intent=eff_intent, write_epoch=epoch, dirty_paths_drained=drained)
        if drained:
            return FreshnessDecision(
                action="drained_dirty",
                path=norm,
                intent=eff_intent,
                refreshed=True,
                write_epoch=get_write_epoch(acc_key, norm),
                dirty_paths_drained=drained,
            )
        return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, write_epoch=epoch)

    if refresh_fn is None:
        return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, write_epoch=epoch)

    # 2. 弹窗选目录（dir_picker）：按盘型 TTL 内复用，超过阈值或空缓存同步单层快刷
    if eff_intent == "dir_picker":
        need_sync = bool(
            force
            or cache_empty
            or (cache_age_seconds is None)
            or (cache_age_seconds >= eff_dir_picker_ttl)
        )
        if not need_sync:
            return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, write_epoch=epoch)
        res, coalesced, skipped, timed_out = _run_single_flight(
            acc_id,
            norm,
            refresh_fn,
            bypass_cooldown=bool(force or cache_empty),
            cooldown_seconds=eff_cooldown,
        )
        if timed_out or _refresh_failed(res):
            return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, refreshed=False, write_epoch=epoch)
        if skipped:
            return FreshnessDecision(action="cooldown_skip", path=norm, intent=eff_intent, write_epoch=epoch)
        return FreshnessDecision(
            action="coalesced" if coalesced else "sync_refreshed",
            path=norm,
            intent=eff_intent,
            refreshed=True,
            coalesced=coalesced,
            write_epoch=epoch,
            result=res,
        )

    # 3. 写前核验（pre_write）：单飞预热最新单层
    if eff_intent == "pre_write":
        res, coalesced, skipped, timed_out = _run_single_flight(
            acc_id,
            norm,
            refresh_fn,
            bypass_cooldown=bool(force),
            cooldown_seconds=eff_cooldown,
        )
        if timed_out or _refresh_failed(res):
            return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, refreshed=False, write_epoch=epoch)
        if skipped:
            return FreshnessDecision(action="cooldown_skip", path=norm, intent=eff_intent, write_epoch=epoch)
        return FreshnessDecision(
            action="coalesced" if coalesced else "sync_refreshed",
            path=norm,
            intent=eff_intent,
            refreshed=True,
            coalesced=coalesced,
            write_epoch=epoch,
            result=res,
        )

    # 4. 默认文件浏览（browse）：空缓存或 force 同步拉；超软 TTL 且无活跃写锁时后台单飞静默刷新
    if force or cache_empty:
        res, coalesced, skipped, timed_out = _run_single_flight(
            acc_id,
            norm,
            refresh_fn,
            bypass_cooldown=bool(force or cache_empty),
            cooldown_seconds=eff_cooldown,
        )
        if timed_out or _refresh_failed(res):
            return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, refreshed=False, write_epoch=epoch)
        if skipped:
            return FreshnessDecision(action="cooldown_skip", path=norm, intent=eff_intent, write_epoch=epoch)
        return FreshnessDecision(
            action="coalesced" if coalesced else "sync_refreshed",
            path=norm,
            intent=eff_intent,
            refreshed=True,
            coalesced=coalesced,
            write_epoch=epoch,
            result=res,
        )

    if cache_age_seconds is not None and cache_age_seconds >= float(soft_ttl_seconds):
        if acc_name and find_overlapping_active_writes(acc_key, norm):
            return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, write_epoch=epoch)

        bg_key = (int(acc_id), norm)
        with _LOCK:
            if bg_key in _BG_INFLIGHT:
                return FreshnessDecision(action="bg_refresh_queued", path=norm, intent=eff_intent, write_epoch=epoch)
            _BG_INFLIGHT.add(bg_key)

        def _bg_worker() -> None:
            try:
                _run_single_flight(
                    acc_id,
                    norm,
                    refresh_fn,
                    bypass_cooldown=False,
                    cooldown_seconds=eff_cooldown,
                )
            except Exception as exc:
                logger.debug("cache_freshness bg refresh skipped account_id=%s path=%s err=%s", acc_id, norm, scrub_sensitive_text(str(exc)))
            finally:
                with _LOCK:
                    _BG_INFLIGHT.discard(bg_key)

        from app.services.background_jobs import background_job_manager

        fut = background_job_manager.submit_ephemeral(_bg_worker, name="cache_bg_refresh")
        if fut is None:
            with _LOCK:
                _BG_INFLIGHT.discard(bg_key)
            return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, write_epoch=epoch)
        return FreshnessDecision(action="bg_refresh_queued", path=norm, intent=eff_intent, write_epoch=epoch)

    return FreshnessDecision(action="use_cache", path=norm, intent=eff_intent, write_epoch=epoch)


def flush_dirty_dirs_now(
    account_id: int,
    *,
    path_filter: str | None = None,
    source: str = "coordinator.dirty_flush",
) -> list[str]:
    """立即消化指定账号的脏目录集合（按父子关系向上合并后执行定向补刷）。

    P1-3 (B-04): 仅在全量消费或消费后 raw_dirty 变空时取消定时器；
    若 path_filter 未命中任何脏目录或仅部分消费，保留/重建原防抖定时器，防止剩余脏目录永久丢失补刷。
    """
    acc_id = int(account_id)
    with _LOCK:
        raw_dirty = _DIRTY_DIRS.get(acc_id)
        if not raw_dirty:
            timer = _DEBOUNCE_TIMERS.pop(acc_id, None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception as exc:
                    logger.debug("cancel debounce timer on empty flush ignored account_id=%s err=%s", acc_id, scrub_sensitive_text(str(exc)))
            return []
        if path_filter:
            nf = _norm_path(path_filter)
            matched = {p for p in raw_dirty if paths_overlap(p, nf)}
            if not matched:
                return []
            raw_dirty.difference_update(matched)
            if not raw_dirty:
                _DIRTY_DIRS.pop(acc_id, None)
                timer = _DEBOUNCE_TIMERS.pop(acc_id, None)
                if timer is not None:
                    try:
                        timer.cancel()
                    except Exception as exc:
                        logger.debug("cancel debounce timer on drained flush ignored account_id=%s err=%s", acc_id, scrub_sensitive_text(str(exc)))
            else:
                # 仍有未消费脏目录：确保防抖定时器存在且活跃
                existing_timer = _DEBOUNCE_TIMERS.get(acc_id)
                if existing_timer is None or not existing_timer.is_alive():
                    new_timer = threading.Timer(
                        DEFAULT_DEBOUNCE_SECONDS,
                        flush_dirty_dirs_now,
                        kwargs={"account_id": acc_id, "source": source},
                    )
                    new_timer.daemon = True
                    _DEBOUNCE_TIMERS[acc_id] = new_timer
                    new_timer.start()
            to_drain = coalesce_dirty_paths(matched)
        else:
            to_drain = coalesce_dirty_paths(raw_dirty)
            _DIRTY_DIRS.pop(acc_id, None)
            timer = _DEBOUNCE_TIMERS.pop(acc_id, None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception as exc:
                    logger.debug("cancel debounce timer on full flush ignored account_id=%s err=%s", acc_id, scrub_sensitive_text(str(exc)))
        acc_meta = _DIRTY_ACCOUNT_META.get(acc_id)
        handler = _DIRTY_DRAIN_HANDLER or _default_dirty_drain
        _STATS["dirty_flushes"] += 1

        active = _DRAINING.setdefault(acc_id, {})
        for path in to_drain:
            active[path] = active.get(path, 0) + 1
    completed = []
    try:
        if acc_meta and acc_meta[0] and not wait_until_writes_clear(
                normalize_account_key(acc_meta[0]), paths=to_drain, timeout_seconds=15.0):
            return []
        result = handler(acc_id, to_drain, source)
        # Registered legacy callbacks complete by normal return, or raise on failure.
        if result is None or result is True:
            completed = to_drain
        elif isinstance(result, (set, list, tuple)):
            completed = [p for p in to_drain if p in result]
        return completed
    except Exception as exc:
        logger.warning("dirty flush failed account=%s err=%s", acc_id, scrub_sensitive_text(str(exc)))
        return []
    finally:
        _requeue_failed_dirty_paths(acc_id, [p for p in to_drain if p not in completed], source)
        with _LOCK:
            for path in to_drain:
                active[path] -= 1
                if not active[path]:
                    del active[path]
                if path in completed:
                    _DIRTY_RETRY_COUNTS.pop((acc_id, path), None)
                    _DELETED_PARENTS.discard((acc_id, path))
            if not active and _DRAINING.get(acc_id) is active:
                del _DRAINING[acc_id]


def emit_change_event(event: ChangeEvent) -> dict[str, Any]:
    """v2.50.0 统一云盘变更调度中枢核心入口：
    1. 推进写屏障 write_epoch + 精准失效适配器实例缓存；
    2. 订阅者 B：若 wake_monitor=True 且不在防循环白名单内，防抖直推唤醒匹配的监控整理源；
    3. 订阅者 A：若 write_through_done=False，合并脏目录并在写锁释放后防抖定向补刷 lsdir_cache（定向补刷禁用 mtime_prune）。
    """
    acc_id = int(event.account_id or 0)
    acc_name = str(event.account_name or "").strip()
    drive_type = str(event.drive_type or "").strip()
    source = str(event.source or "coordinator.mutation").strip()
    merged = coalesce_dirty_paths(event.affected_paths) or ["/"]

    with _LOCK:
        _STATS["change_events_emitted"] += 1

    acc_key = normalize_account_key(acc_name) if acc_name else f"cloud:id:{acc_id}"
    new_epoch = mark_account_write_epoch(acc_key, paths=merged)

    if event.invalidate_adapter_cache and (acc_name or drive_type):
        _invalidate_process_adapter_cache(drive_type=drive_type, account_name=acc_name)

    try:
        from app.services import core_client

        core_client.schedule_edge_invalidation(
            event="path_mutated",
            drive_type=drive_type,
            account_id=acc_id,
            paths=merged,
            clear_all=False,
        )
    except Exception as edge_exc:
        logger.debug("edge webhook emit_change_event skipped err=%s", scrub_sensitive_text(str(edge_exc)))

    woken_sources: list[int] = []
    src_low = source.lower()
    if event.wake_monitor and acc_name and not any(src_low.startswith(pfx) for pfx in _MONITOR_WAKEUP_IGNORED_PREFIXES):
        try:
            from app.services.monitor_organize.internal_hook import on_drive_mutation

            woken_sources = on_drive_mutation(account_name=acc_name, affected_paths=merged, source=source)
            if woken_sources:
                with _LOCK:
                    _STATS["monitor_wakeups"] += len(woken_sources)
        except Exception as hook_exc:
            logger.debug("monitor internal hook skipped account=%s err=%s", acc_name, scrub_sensitive_text(str(hook_exc)))

    if event.write_through_done or acc_id <= 0:
        return {
            "account_id": acc_id,
            "write_epoch": new_epoch,
            "write_through_done": True,
            "dirty_queued": [],
            "woken_monitor_sources": woken_sources,
        }

    with _LOCK:
        bucket = _DIRTY_DIRS.setdefault(acc_id, set())
        before_cnt = len(bucket) + len(merged)
        bucket.update(merged)
        collapsed = coalesce_dirty_paths(bucket)
        _DIRTY_DIRS[acc_id] = set(collapsed)
        for p in bucket:
            key = (acc_id, p)
            if p not in _DIRTY_DIRS[acc_id]:
                _DELETED_PARENTS.discard(key)
                _DIRTY_RETRY_COUNTS.pop(key, None)
            elif p in merged:
                _QUARANTINED.pop(key, None)
                if event.source == "sync_executor:delete_source":
                    _DELETED_PARENTS.add(key)
                else:
                    _DELETED_PARENTS.discard(key)
        if len(collapsed) < before_cnt:
            _STATS["coalesced_count"] += max(0, before_cnt - len(collapsed))
        _DIRTY_ACCOUNT_META[acc_id] = (acc_name, drive_type)

        prev_timer = _DEBOUNCE_TIMERS.pop(acc_id, None)
        if prev_timer is not None:
            try:
                prev_timer.cancel()
            except Exception as exc:
                logger.debug("cancel prev debounce timer ignored account_id=%s err=%s", acc_id, scrub_sensitive_text(str(exc)))
        delay = max(0.05, float(event.debounce_seconds))
        timer = threading.Timer(delay, flush_dirty_dirs_now, kwargs={"account_id": acc_id, "source": source})
        timer.daemon = True
        _DEBOUNCE_TIMERS[acc_id] = timer
        timer.start()

    return {
        "account_id": acc_id,
        "write_epoch": new_epoch,
        "write_through_done": False,
        "dirty_queued": collapsed,
        "woken_monitor_sources": woken_sources,
    }


def notify_mutation(
    account: Any,
    affected_paths: list[str] | tuple[str, ...] | set[str] | str,
    *,
    write_through_done: bool = False,
    invalidate_adapter_cache: bool = True,
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
    source: str = "coordinator.mutation",
    wake_monitor: bool = True,
) -> dict[str, Any]:
    """操作后统一记账原语（归口 emit_change_event，建议始终放在 try...finally 中调用）。"""
    acc_id, acc_name, drive_type = _account_meta(account)
    if isinstance(affected_paths, str):
        raw_list = [affected_paths]
    else:
        raw_list = list(affected_paths or ())
    return emit_change_event(
        ChangeEvent(
            account_id=acc_id,
            account_name=acc_name,
            drive_type=drive_type,
            affected_paths=raw_list,
            source=source,
            write_through_done=bool(write_through_done),
            invalidate_adapter_cache=bool(invalidate_adapter_cache),
            wake_monitor=bool(wake_monitor),
            debounce_seconds=float(debounce_seconds),
        )
    )


@contextmanager
def track_mutation(
    account: Any,
    affected_paths: list[str] | tuple[str, ...] | set[str] | str,
    *,
    write_through_done: bool = False,
    invalidate_adapter_cache: bool = True,
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
    source: str = "coordinator.mutation",
) -> Iterator[dict[str, Any]]:
    """强绑 try...finally 的变更记账上下文：中途异常或安全停止，只要发出过写操作仍会标脏收尾补刷。"""
    state: dict[str, Any] = {
        "write_through_done": bool(write_through_done),
        "mutated": True,
        "extra_paths": [],
    }
    try:
        yield state
    finally:
        if state.get("mutated", True):
            base_paths = [affected_paths] if isinstance(affected_paths, str) else list(affected_paths or ())
            extra = state.get("extra_paths") or []
            notify_mutation(
                account,
                [*base_paths, *extra],
                write_through_done=bool(state.get("write_through_done", False)),
                invalidate_adapter_cache=invalidate_adapter_cache,
                debounce_seconds=debounce_seconds,
                source=source,
            )


def report_cache_miss_and_heal(
    db: Any,
    account: Any,
    path: str,
    *,
    refresh_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """外部云盘 App 改名/移走/删除撞错自愈原语。

    绕过普通 15s 冷却（保留 3s 防死循环护栏），对该单层目录执行 1 次 Single-Flight 急诊快刷并统计 `self_heal_hits`。
    """
    _ = db
    acc_id, acc_name, drive_type = _account_meta(account)
    norm = _norm_path(path)
    key = (int(acc_id), norm)
    now_mono = time.monotonic()

    with _LOCK:
        last_heal = _LAST_HEAL_AT.get(key, 0.0)
        if last_heal > 0.0 and (now_mono - last_heal) < SELF_HEAL_MIN_INTERVAL_SECONDS:
            return {
                "healed": False,
                "reason": "heal_throttled",
                "account_id": acc_id,
                "path": norm,
            }
        _lru_set(_LAST_HEAL_AT, key, now_mono)
        _STATS["self_heal_hits"] += 1

    if acc_name or drive_type:
        _invalidate_process_adapter_cache(drive_type=drive_type, account_name=acc_name)
    if acc_name:
        mark_account_write_epoch(normalize_account_key(acc_name), paths=norm)

    try:
        from app.services import core_client

        core_client.schedule_edge_invalidation(
            event="path_mutated",
            drive_type=drive_type,
            account_id=acc_id,
            paths=[norm],
            clear_all=False,
        )
    except Exception as edge_exc:
        logger.debug("edge webhook report_cache_miss_and_heal skipped err=%s", scrub_sensitive_text(str(edge_exc)))

    if refresh_fn is None:
        return {
            "healed": True,
            "coalesced": False,
            "account_id": acc_id,
            "path": norm,
            "result": None,
        }

    res, coalesced, _skipped, timed_out = schedule_account_cache_op(
        acc_id,
        norm,
        refresh_fn,
        priority=CachePriority.P0_EMERGENCY_302,
        bypass_cooldown=True,
        cooldown_seconds=0.0,
    )
    if timed_out:
        return {
            "healed": False,
            "reason": "single_flight_timeout",
            "coalesced": False,
            "account_id": acc_id,
            "path": norm,
            "result": None,
        }
    return {
        "healed": True,
        "coalesced": coalesced,
        "account_id": acc_id,
        "path": norm,
        "result": res,
    }


def probe_parent_mtime_changed(account: Any, parent_path: str, current_mtime_token: str | int | float | None) -> bool:
    """可选父目录 mtime 轻探针：仅当顶层目录修改时间指纹变化时返回 True（首次记录视为未变化或由调用方决定）。"""
    acc_id, _, _ = _account_meta(account)
    norm = _norm_path(parent_path)
    token = str(current_mtime_token or "").strip()
    if acc_id <= 0 or not token:
        return False
    key = (acc_id, norm)
    with _LOCK:
        prev = _PARENT_MTIME_TOKENS.get(key)
        _lru_set(_PARENT_MTIME_TOKENS, key, token)
        if prev is None:
            return False
        return prev != token


def snapshot_coordinator_stats() -> dict[str, Any]:
    """供 `/api/diagnostics/status` 输出统一云盘变更与缓存调度中枢实时指标（含全部子采集器与订阅者状态）。"""
    with _LOCK:
        pending_dirty = {
            str(acc_id): sorted(paths)
            for acc_id, paths in _DIRTY_DIRS.items()
            if paths
        }
        inflight = [
            {"account_id": acc_id, "path": p}
            for acc_id, p in sorted(_INFLIGHT.keys())
        ]
        stats_copy = dict(_STATS)

    internal_hook_info: dict[str, Any] = {}
    local_watcher_info: dict[str, Any] = {}
    sidecar_mirror_info: dict[str, Any] = {}
    try:
        from app.services.monitor_organize.internal_hook import get_internal_hook_stats

        internal_hook_info = get_internal_hook_stats()
    except Exception as exc:
        logger.debug("snapshot internal_hook stats skipped: %s", exc)
    try:
        from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

        local_watcher_info = local_monitor_watch_manager.status()
    except Exception as exc:
        logger.debug("snapshot local_watcher stats skipped: %s", exc)
    try:
        from app.services.dl302_strm_parts.sidecar_mirror import get_sidecar_mirror_status

        sidecar_mirror_info = get_sidecar_mirror_status()
    except Exception as exc:
        logger.debug("snapshot sidecar_mirror stats skipped: %s", exc)

    lsdir_dedup_info: dict[str, Any] = {}
    mutation_bus_info: dict[str, Any] = {}
    try:
        from app.services.drive_account_lsdir_cache import get_lsdir_dedup_diagnostics

        lsdir_dedup_info = get_lsdir_dedup_diagnostics()
    except Exception as exc:
        logger.debug("snapshot lsdir_dedup stats skipped: %s", exc)
    try:
        from app.services.storage_mutation_bus import get_mutation_bus_stats

        mutation_bus_info = get_mutation_bus_stats()
    except Exception as exc:
        logger.debug("snapshot mutation_bus stats skipped: %s", exc)

    return {
        "pending_dirty_dirs": pending_dirty,
        "pending_dirty_count": sum(len(v) for v in pending_dirty.values()),
        "inflight_refreshes": inflight,
        "inflight_count": len(inflight),
        "coalesced_count": int(stats_copy["coalesced_count"]),
        "self_heal_hits": int(stats_copy["self_heal_hits"]),
        "cooldown_skips": int(stats_copy["cooldown_skips"]),
        "dirty_flushes": int(stats_copy["dirty_flushes"]),
        "adapter_cache_invalidations": int(stats_copy["adapter_cache_invalidations"]),
        "change_events_emitted": int(stats_copy["change_events_emitted"]),
        "monitor_wakeups": int(stats_copy["monitor_wakeups"]),
        "p0_preemptions": int(stats_copy.get("p0_preemptions", 0)),
        "priority_dispatches": int(stats_copy.get("priority_dispatches", 0)),
        "lsdir_dedup": lsdir_dedup_info,
        "mutation_bus": mutation_bus_info,
        "internal_hook": internal_hook_info,
        "local_watcher": local_watcher_info,
        "sidecar_mirror": sidecar_mirror_info,
    }
