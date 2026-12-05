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

from contextlib import contextmanager
from dataclasses import dataclass
import threading
import time
from typing import Any, Iterator


class AccountWriteBusyError(RuntimeError):
    """同账号同/重叠目录写协调锁等待超时。"""


@dataclass
class _WriteLease:
    account_key: str
    paths: tuple[str, ...]
    owner: str
    thread_id: int
    acquired_at: float


_COND_LOCK = threading.Lock()
_COND = threading.Condition(_COND_LOCK)
_ACTIVE_LEASES: list[_WriteLease] = []
_WRITE_SEQ = 0
_WRITE_EVENTS: dict[str, list[tuple[int, tuple[str, ...]]]] = {}
_MAX_WRITE_EVENTS_PER_ACCOUNT = 128


def _record_write_event_locked(account_key: str, norm_paths: tuple[str, ...]) -> int:
    global _WRITE_SEQ
    _WRITE_SEQ += 1
    events = _WRITE_EVENTS.setdefault(account_key, [])
    events.append((_WRITE_SEQ, norm_paths))
    if len(events) > _MAX_WRITE_EVENTS_PER_ACCOUNT:
        del events[: len(events) - _MAX_WRITE_EVENTS_PER_ACCOUNT]
    return _WRITE_SEQ


def normalize_account_key(account_name: str | None = None, *, is_local: bool = False) -> str:
    if is_local:
        return "local"
    name = str(account_name or "").strip()
    return f"cloud:{name}" if name else "cloud:__default__"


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


def paths_overlap(a: str, b: str) -> bool:
    pa = _norm_path(a)
    pb = _norm_path(b)
    if pa == "/" or pb == "/" or pa == pb:
        return True
    return pa.startswith(pb + "/") or pb.startswith(pa + "/")


def _conflicts_locked(account_key: str, paths: tuple[str, ...], thread_id: int) -> _WriteLease | None:
    for lease in _ACTIVE_LEASES:
        if lease.account_key != account_key:
            continue
        if lease.thread_id == thread_id:
            # 同线程可重入，不自锁
            continue
        for p1 in paths:
            for p2 in lease.paths:
                if paths_overlap(p1, p2):
                    return lease
    return None


@contextmanager
def acquire_account_write(
    account_key: str,
    *,
    paths: list[str] | tuple[str, ...] | str = "/",
    owner: str = "write",
    wait_seconds: float = 120.0,
) -> Iterator[None]:
    """获取同账号/重叠目录的写协调租约，退出上下文时自动释放并唤醒等待线程。"""
    acc = str(account_key or "").strip() or "cloud:__default__"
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
    )

    with _COND:
        while True:
            blocker = _conflicts_locked(acc, norm_paths, tid)
            if blocker is None:
                _ACTIVE_LEASES.append(lease)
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
            _record_write_event_locked(acc, norm_paths)
            _COND.notify_all()


def mark_account_write_epoch(
    account_key: str,
    *,
    paths: list[str] | tuple[str, ...] | str = "/",
) -> int:
    """显式推进账号/目录写代际（供非持锁短写或外部变更通知触发 ABA 保护）。"""
    acc = str(account_key or "").strip() or "cloud:__default__"
    if isinstance(paths, str):
        norm_paths = (_norm_path(paths),)
    else:
        cleaned = [_norm_path(p) for p in paths if str(p or "").strip()]
        norm_paths = tuple(dict.fromkeys(cleaned)) or ("/",)
    with _COND:
        return _record_write_event_locked(acc, norm_paths)


def get_write_epoch(account_key: str, path: str = "/") -> int:
    """返回与指定账号/目录重叠的最近一次写代际号（0 表示尚未发生写操作）。"""
    acc = str(account_key or "").strip()
    if not acc:
        return 0
    target = _norm_path(path)
    with _COND:
        events = _WRITE_EVENTS.get(acc)
        if not events:
            return 0
        for seq, ev_paths in reversed(events):
            for ep in ev_paths:
                if paths_overlap(ep, target):
                    return seq
    return 0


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
    """返回当前与指定账号和目录重叠的活跃写租约列表（供文件管理前台防撞横幅与扫描 ABA 判定）。"""
    acc = str(account_key or "").strip()
    if not acc:
        return []
    target = _norm_path(path)
    now = time.time()
    out: list[dict[str, Any]] = []
    with _COND:
        for lease in _ACTIVE_LEASES:
            if lease.account_key != acc:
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
