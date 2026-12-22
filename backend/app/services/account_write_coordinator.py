"""v2.42.0 统一账号/目录级写协调锁（收敛监控整理 / 手动整理 / 库内重整 / 追剧转存四套写路径）。

设计原则：
1. 跨账号 100% 并发零互斥（账号 A 与账号 B 互不阻塞）；
2. 同账号下按规范化目录前缀做重叠判定：互不相交目录（如 `/影视/电影` 与 `/影视/综艺`）可并行，
   祖先/子孙/同目录（如 `/` 与 `/影视/综艺`）自动串行排队，杜绝并发移动/改名/删空目录踩踏；
3. 同线程天然可重入（reentrant），避免嵌套调用死锁；
4. 支持可配置等待超时（超时抛 `AccountWriteBusyError`），绝不静默丢弃或无限挂死；
5. 提供 `snapshot_active_writes()` 供运维观测。
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
import os
import threading
import time
from typing import Any, Iterator

from app.core.errors import AccountWriteBusyError


@dataclass
class _WriteLease:
    account_key: str
    paths: tuple[str, ...]
    owner: str
    thread_id: int
    acquired_at: float
    planning: bool = False


_COND_LOCK = threading.Lock()
_COND = threading.Condition(_COND_LOCK)
_ACTIVE_LEASES: list[_WriteLease] = []
_WRITE_SEQ = 0
_WRITE_EVENTS: dict[str, list[tuple[int, tuple[str, ...]]]] = {}
_MAX_WRITE_EVENTS_PER_ACCOUNT = 128
_EVICTED_THROUGH: dict[str, int] = {}
_EVICTED_PATH_EPOCH: dict[str, dict[str, int]] = {}
_MAX_EVICTED_PATHS = 1024


def _record_write_event_locked(account_key: str, norm_paths: tuple[str, ...]) -> int:
    global _WRITE_SEQ
    _WRITE_SEQ += 1
    events = _WRITE_EVENTS.setdefault(account_key, [])
    events.append((_WRITE_SEQ, norm_paths))
    if len(events) > _MAX_WRITE_EVENTS_PER_ACCOUNT:
        seq, paths = events.pop(0)
        epochs = _EVICTED_PATH_EPOCH.setdefault(account_key, {})
        for path in paths:
            epochs[path] = seq
            if len(epochs) > _MAX_EVICTED_PATHS:
                # This event supersedes every previously evicted sequence.
                _EVICTED_THROUGH[account_key] = seq
                epochs.clear()
                break
    return _WRITE_SEQ


def normalize_account_key(account_name: str | None = None, *, is_local: bool = False, drive_type: str = "") -> str:
    if is_local:
        return "local"
    # 账号名全局唯一。保留旧调用者的互斥域，显式指定驱动时按驱动区分。
    name = str(account_name or "").strip().casefold() or "__default__"
    drive = str(drive_type or "").strip().casefold()
    return f"cloud:{name}" + (f"|{drive}" if drive else "")


def _norm_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text == "/":
        return "/"
    if not text.startswith("/"):
        text = "/" + text
    import posixpath
    import unicodedata
    return posixpath.normpath("/" + unicodedata.normalize("NFKD", text).casefold().lstrip("/"))


def paths_overlap(a: str, b: str) -> bool:
    pa = _norm_path(a)
    pb = _norm_path(b)
    if pa == "/" or pb == "/" or pa == pb:
        return True
    return pa.startswith(pb + "/") or pb.startswith(pa + "/")


def _key_matches(left, right):
    a, _, drive_a = left.strip().casefold().partition("|")
    b, _, drive_b = right.strip().casefold().partition("|")
    return a == b and (not drive_a or not drive_b or drive_a == drive_b)


def _conflicts_locked(account_key: str, paths: tuple[str, ...], thread_id: int) -> _WriteLease | None:
    for lease in _ACTIVE_LEASES:
        if not _key_matches(lease.account_key, account_key):
            continue
        if lease.thread_id == thread_id:
            # 同线程可重入，不自锁
            continue
        for p1 in paths:
            for p2 in lease.paths:
                if paths_overlap(p1, p2):
                    return lease
    return None


def acquire_plan_lease(account_key, *, paths, owner, wait_seconds):
    """同源/重叠目标的监控计划串行，空计划不影响写入纪元。"""
    return _lease(account_key, paths=paths, owner=owner, wait_seconds=wait_seconds, planning=True)


def acquire_account_write(account_key: str, *, paths: list[str] | tuple[str, ...] | str = "/",
                          owner: str = "write", wait_seconds: float = 120.0):
    return _lease(account_key, paths=paths, owner=owner, wait_seconds=wait_seconds)


@contextmanager
def _lease(
    account_key: str,
    *,
    paths: list[str] | tuple[str, ...] | str = "/",
    owner: str = "write",
    wait_seconds: float = 120.0,
    planning: bool = False,
) -> Iterator[None]:
    """获取同账号/重叠目录的写协调租约，退出上下文时自动释放并唤醒等待线程。"""
    if not planning:
        from app.services.backup_restore_parts.generational_state import (
            assert_external_writes_enabled,
            is_generation_first_write_hook_suppressed,
        )

        if not is_generation_first_write_hook_suppressed():
            assert_external_writes_enabled(str(owner or "外部存储写入"))
    acc = str(account_key or "").strip().casefold() or "cloud:__default__"
    if isinstance(paths, str):
        norm_paths = (_norm_path(paths),)
    else:
        cleaned = [_norm_path(p) for p in paths if str(p or "").strip()]
        norm_paths = tuple(dict.fromkeys(cleaned)) or ("/",)

    tid = threading.get_ident()
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    lease = _WriteLease(
        account_key=acc,
        paths=norm_paths,
        owner=str(owner or "write")[:80],
        thread_id=tid,
        acquired_at=time.time(),
        planning=planning,
    )

    with _COND:
        while True:
            blocker = _conflicts_locked(acc, norm_paths, tid)
            if blocker is None:
                _ACTIVE_LEASES.append(lease)
                if not planning:
                    _record_write_event_locked(acc, norm_paths)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AccountWriteBusyError(
                    f"账号 {acc} 目录 {norm_paths} 正被「{blocker.owner}」写入占用，等待超时"
                )
            _COND.wait(timeout=min(remaining, 0.5))

    try:
        yield
    finally:
        with _COND:
            if lease in _ACTIVE_LEASES:
                _ACTIVE_LEASES.remove(lease)
            if not planning:
                _record_write_event_locked(acc, norm_paths)
            _COND.notify_all()


def mark_account_write_epoch(
    account_key: str,
    *,
    paths: list[str] | tuple[str, ...] | str = "/",
) -> int:
    """显式推进账号/目录写代际（供非持锁短写或外部变更通知触发 ABA 保护）。"""
    acc = str(account_key or "").strip().casefold() or "cloud:__default__"
    if isinstance(paths, str):
        norm_paths = (_norm_path(paths),)
    else:
        cleaned = [_norm_path(p) for p in paths if str(p or "").strip()]
        norm_paths = tuple(dict.fromkeys(cleaned)) or ("/",)
    with _COND:
        return _record_write_event_locked(acc, norm_paths)


def _write_epoch_locked(acc: str, target: str) -> int:
    latest = 0
    for key, events in _WRITE_EVENTS.items():
        if not _key_matches(key, acc):
            continue
        for seq, ev_paths in reversed(events):
            if any(paths_overlap(p, target) for p in ev_paths):
                latest = max(latest, seq)
                break
        else:
            latest = max(latest, max(
                (seq for p, seq in _EVICTED_PATH_EPOCH.get(key, {}).items() if paths_overlap(p, target)),
                default=_EVICTED_THROUGH.get(key, 0)))
    return latest


def get_write_epoch(account_key: str, path: str = "/") -> int:
    """返回与指定账号/目录重叠的最近一次写代际号（0 表示尚未发生写操作）。"""
    acc = str(account_key or "").strip()
    if not acc:
        return 0
    target = _norm_path(path)
    with _COND:
        return _write_epoch_locked(acc, target)


def is_write_snapshot_stale(account_key: str, path: str, epoch_before: int) -> bool:
    """在同一把锁下检查代际与实际写入。整理计划本身不写盘，嵌套的写租约仍须拦截。"""
    acc = str(account_key or "").strip()
    if not acc:
        return False
    target = _norm_path(path)
    with _COND:
        return _write_epoch_locked(acc, target) != epoch_before or any(
            not lease.planning and _key_matches(lease.account_key, acc)
            and any(paths_overlap(p, target) for p in lease.paths)
            for lease in _ACTIVE_LEASES
        )


def wait_until_writes_clear(
    account_key: str,
    *,
    paths: list[str] | tuple[str, ...] | str = "/",
    timeout_seconds: float = 15.0,
) -> bool:
    """等待同账号重叠目录上的活跃写租约释放（不抢占写锁，专供定向扫描防读半成品）。"""
    acc = str(account_key or "").strip()
    if not acc:
        return True
    if isinstance(paths, str):
        norm_paths = (_norm_path(paths),)
    else:
        cleaned = [_norm_path(p) for p in paths if str(p or "").strip()]
        norm_paths = tuple(dict.fromkeys(cleaned)) or ("/",)
    tid = threading.get_ident()
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    with _COND:
        while True:
            blocker = _conflicts_locked(acc, norm_paths, tid)
            if blocker is None:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _COND.wait(timeout=min(remaining, 0.5))


def find_overlapping_active_writes(account_key: str, path: str = "/") -> list[dict[str, Any]]:
    """供文件管理前台显示冲突，包含整理计划预留的目录。"""
    acc = str(account_key or "").strip()
    if not acc:
        return []
    target = _norm_path(path)
    now = time.time()
    out: list[dict[str, Any]] = []
    with _COND:
        for lease in _ACTIVE_LEASES:
            if not _key_matches(lease.account_key, acc):
                continue
            if any(paths_overlap(p, target) for p in lease.paths):
                out.append(
                    {
                        "account_key": lease.account_key,
                        "paths": list(lease.paths),
                        "owner": lease.owner,
                        "held_seconds": round(max(0.0, now - lease.acquired_at), 2),
                    }
                )
    return out


def snapshot_active_writes() -> list[dict[str, Any]]:
    now = time.time()
    with _COND:
        return [
            {
                "account_key": lease.account_key,
                "paths": list(lease.paths),
                "owner": lease.owner,
                "thread_id": lease.thread_id,
                "held_seconds": round(max(0.0, now - lease.acquired_at), 2),
            }
            for lease in _ACTIVE_LEASES
        ]


# ---------------------------------------------------------------------------
# v3.3.0 Stage 1B (INV-330-01): 统一三写入口播放播种预算（123 临时副本 / 子号 JIT / CAS 物化）
# ---------------------------------------------------------------------------

_BUDGET_LOCK = threading.Lock()
_BUDGET_ATTEMPT_TS: dict[int, deque[float]] = {}
_BUDGET_CREATED_TOTAL: dict[tuple[int, str], int] = {}
_BUDGET_ATTEMPT_TOTAL: dict[tuple[int, str], int] = {}
_BUDGET_REJECTED_TOTAL: dict[tuple[int, str], int] = {}


def _env_budget_int(name: str, default: int, *, lo: int = 1, hi: int = 100_000) -> int:
    raw = str(os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        return default


def get_explicit_env_write_budgets() -> tuple[int | None, int | None]:
    return (
        _env_budget_int("PLAYBACK_WRITE_MAX_PER_MIN", 0, lo=1, hi=5000) or None,
        _env_budget_int("PLAYBACK_WRITE_MAX_PER_HOUR", 0, lo=5, hi=50000) or None,
    )


def get_env_playback_write_budget_defaults() -> tuple[int, int]:
    """无副作用读取环境变量写频控默认值，绝不受运行态内存覆盖值污染。"""
    minute, hour = get_explicit_env_write_budgets()
    return minute or 30, hour or 240


_BUDGET_MAX_PER_MIN: int | None = None
_BUDGET_MAX_PER_HOUR: int | None = None


def configure_playback_write_budget(*, max_per_minute: int | None = None, max_per_hour: int | None = None) -> None:
    """运行期/测试配置统一三写入口的账号级每分钟与每小时写入上限（传 None 恢复默认/环境变量）。"""
    global _BUDGET_MAX_PER_MIN, _BUDGET_MAX_PER_HOUR
    with _BUDGET_LOCK:
        _BUDGET_MAX_PER_MIN = int(max_per_minute) if max_per_minute is not None else None
        _BUDGET_MAX_PER_HOUR = int(max_per_hour) if max_per_hour is not None else None


def reset_playback_write_budget() -> None:
    """清空统一播种预算滑窗与统计（专供测试隔离）。"""
    global _BUDGET_MAX_PER_MIN, _BUDGET_MAX_PER_HOUR
    with _BUDGET_LOCK:
        _BUDGET_ATTEMPT_TS.clear()
        _BUDGET_CREATED_TOTAL.clear()
        _BUDGET_ATTEMPT_TOTAL.clear()
        _BUDGET_REJECTED_TOTAL.clear()
        _BUDGET_MAX_PER_MIN = None
        _BUDGET_MAX_PER_HOUR = None


def gc_allowed(aid, drive, purpose, bind=None, *, root=None, purge=False):
    from app.db.session import session_scope
    from app.services.routing_v2 import replica_state, policy_store

    with session_scope(bind=bind, auto_commit=False) as reader:
        policy = policy_store.compiled(reader, policy_store.ensure_policy_v2_initialized(reader))
        node = replica_state.node_for(policy, aid)
        cap = policy.effective_drives.get(drive)
        if not node or node.drive_type != drive or not cap or not cap.auto_eviction or not cap.remote_delete:
            return False
        if purpose == "ephemeral_gc":
            return drive == "123pan"
        return (purpose == "replica_gc" and node.role in {"playback", "cas_backup"}
                and (root is None or node.replica_cache_dir == root) and (not purge or cap.recycle_purge))


def _write_caps(drive, bind):
    from app.core.routing_v2_contracts import PROVIDER_CAPABILITIES, RoutingPolicyV2
    from app.services.community_rules_bundle import get_drive_risk_hint

    cap = PROVIDER_CAPABILITIES.get(drive)
    if not cap:
        return None
    hints = {
        "write_per_min": get_drive_risk_hint(drive, "write_per_min", cap.write_per_min),
        "write_per_hour": get_drive_risk_hint(drive, "write_per_hour", cap.write_per_hour),
    }
    if (hints["write_per_min"], hints["write_per_hour"]) == (cap.write_per_min, cap.write_per_hour):
        return cap
    # Check persisted overrides only for drives with signed write limits, outside the budget lock.
    from app.db.session import session_scope
    from app.services.routing_v2.policy_store import latest, routing_defaults

    with session_scope(bind=bind, auto_commit=False) as reader:
        row = latest(reader)
        packs = RoutingPolicyV2.model_validate_json(row.policy_json).drive_packs if row else {}
        changes = routing_defaults(reader, packs, {drive: hints})
    return cap.model_copy(update=changes.get(drive, {}))


def check_and_record_playback_write_attempt(
    account_id: int,
    source: str,
    *,
    purpose: str = "seeding",
    drive_type: str = "",
    session_bind=None,
    max_per_minute: int | None = None,
    max_per_hour: int | None = None,
) -> tuple[bool, str]:
    """三写入口统一的账号级写尝试配额检查：同时计量 `write_attempts` 并拦截风暴写盘。"""
    from app.services.pro_engine_bridge import module, enabled
    if purpose == "ephemeral" and not enabled("pan123"):
        return False, "license_required"
    if purpose in {"seeding", "cas_rematerialize"}:
        routing = module("routing")
        if not routing or not routing.can_materialize() or (purpose == "cas_rematerialize" and not routing.can_failover()):
            return False, "license_required"
    aid = int(account_id or 0)
    src = str(source or "unknown").strip() or "unknown"
    if src in ("gc_delete", "gc_purge") and purpose not in ("replica_gc", "ephemeral_gc"):
        return False, "invalid_gc_purpose"
    if purpose in ("replica_gc", "ephemeral_gc") and not gc_allowed(
            aid, drive_type, purpose, session_bind, purge=src == "gc_purge"):
        return False, "remote_delete_disabled"
    if aid <= 0:
        return True, ""
    cap = _write_caps(drive_type, session_bind)
    now = time.monotonic()
    with _BUDGET_LOCK:
        eff_min = (
            int(max_per_minute)
            if max_per_minute is not None
            else (_BUDGET_MAX_PER_MIN if _BUDGET_MAX_PER_MIN is not None else _env_budget_int("PLAYBACK_WRITE_MAX_PER_MIN", 30))
        )
        eff_hr = (
            int(max_per_hour)
            if max_per_hour is not None
            else (_BUDGET_MAX_PER_HOUR if _BUDGET_MAX_PER_HOUR is not None else _env_budget_int("PLAYBACK_WRITE_MAX_PER_HOUR", 240))
        )
        if cap:
            from app.core.routing_v2_contracts import PROVIDER_CAPABILITIES
            builtin = PROVIDER_CAPABILITIES[drive_type]
            explicit_min = max_per_minute is not None or _BUDGET_MAX_PER_MIN is not None
            explicit_hr = max_per_hour is not None or _BUDGET_MAX_PER_HOUR is not None
            eff_min = min(eff_min, builtin.write_per_min if explicit_min else cap.write_per_min)
            eff_hr = min(eff_hr, builtin.write_per_hour if explicit_hr else cap.write_per_hour)
        q = _BUDGET_ATTEMPT_TS.setdefault(aid, deque())
        cutoff_hr = now - 3600.0
        while q and q[0] < cutoff_hr:
            q.popleft()
        cutoff_min = now - 60.0
        recent_min = sum(1 for ts in q if ts >= cutoff_min)
        if recent_min >= eff_min:
            _BUDGET_REJECTED_TOTAL[(aid, src)] = _BUDGET_REJECTED_TOTAL.get((aid, src), 0) + 1
            return False, f"playback_write_budget_minute_exceeded:{drive_type or src}"
        if len(q) >= eff_hr:
            _BUDGET_REJECTED_TOTAL[(aid, src)] = _BUDGET_REJECTED_TOTAL.get((aid, src), 0) + 1
            return False, f"playback_write_budget_hour_exceeded:{drive_type or src}"
        q.append(now)
        _BUDGET_ATTEMPT_TOTAL[(aid, src)] = _BUDGET_ATTEMPT_TOTAL.get((aid, src), 0) + 1
    # Keep the local operator cap, then charge the durable shared budget outside the lock.
    if cap:
        from app.services.core_client import request_dataplane_write_permit
        decision = request_dataplane_write_permit(aid, drive_type, purpose=purpose, session_bind=session_bind)
        if not decision[0]:
            with _BUDGET_LOCK:
                _BUDGET_REJECTED_TOTAL[aid, src] = _BUDGET_REJECTED_TOTAL.get((aid, src), 0) + 1
        return decision
    return True, ""


def record_playback_replica_created(account_id: int, source: str) -> None:
    """记录成功创建的新播放/临时/CAS 副本数（与 `write_attempts` 双指标独立统计）。"""
    aid = int(account_id or 0)
    src = str(source or "unknown").strip() or "unknown"
    if aid <= 0:
        return
    with _BUDGET_LOCK:
        _BUDGET_CREATED_TOTAL[(aid, src)] = _BUDGET_CREATED_TOTAL.get((aid, src), 0) + 1


def snapshot_playback_write_budget() -> dict[str, Any]:
    """返回脱敏后的三写入口统一播种预算观测快照（按账号与来源汇总）。"""
    now = time.monotonic()
    with _BUDGET_LOCK:
        eff_min = _BUDGET_MAX_PER_MIN if _BUDGET_MAX_PER_MIN is not None else _env_budget_int("PLAYBACK_WRITE_MAX_PER_MIN", 30)
        eff_hr = _BUDGET_MAX_PER_HOUR if _BUDGET_MAX_PER_HOUR is not None else _env_budget_int("PLAYBACK_WRITE_MAX_PER_HOUR", 240)
        by_account: dict[str, dict[str, Any]] = {}
        all_aids = set(_BUDGET_ATTEMPT_TS.keys()) | {k[0] for k in _BUDGET_ATTEMPT_TOTAL} | {k[0] for k in _BUDGET_CREATED_TOTAL} | {k[0] for k in _BUDGET_REJECTED_TOTAL}
        for aid in sorted(all_aids):
            q = _BUDGET_ATTEMPT_TS.get(aid) or deque()
            cutoff_hr = now - 3600.0
            cutoff_min = now - 60.0
            sources: dict[str, dict[str, int]] = {}
            for src in ("pan123_ephemeral", "sub_player_jit", "cas_auto_materialize"):
                att = _BUDGET_ATTEMPT_TOTAL.get((aid, src), 0)
                cre = _BUDGET_CREATED_TOTAL.get((aid, src), 0)
                rej = _BUDGET_REJECTED_TOTAL.get((aid, src), 0)
                if att or cre or rej:
                    sources[src] = {"write_attempts": att, "replicas_created": cre, "rejected": rej}
            by_account[str(aid)] = {
                "last_minute_attempts": sum(1 for ts in q if ts >= cutoff_min),
                "last_hour_attempts": sum(1 for ts in q if ts >= cutoff_hr),
                "write_attempts_total": sum(v for (a, _), v in _BUDGET_ATTEMPT_TOTAL.items() if a == aid),
                "replicas_created_total": sum(v for (a, _), v in _BUDGET_CREATED_TOTAL.items() if a == aid),
                "rejected_total": sum(v for (a, _), v in _BUDGET_REJECTED_TOTAL.items() if a == aid),
                "by_source": sources,
            }
        return {
            "max_per_minute": eff_min,
            "max_per_hour": eff_hr,
            "accounts": by_account,
        }


def require_replica_write(account_id: int, drive_type: str, operation: str, *, purpose: str = "seeding", session_bind=None) -> None:
    ok, reason = check_and_record_playback_write_attempt(account_id, operation, drive_type=drive_type, purpose=purpose, session_bind=session_bind)
    if not ok:
        raise RuntimeError(reason)
