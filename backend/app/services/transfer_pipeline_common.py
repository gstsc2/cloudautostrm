"""同步执行器与跨盘迁移公共流水线基础设施（v3.2.0 WP-2 去重收口）。

收口 `sync_executor.py`、`sync_executor_dl302.py` 与 `library_migrate.py` 重复的：
1. 取消异常与取消探针（`SyncCancelled`、`SyncCancelChecker`）；
2. 短事务读写封装与 SQLite 锁竞争指数退避重试（`read_with_short_session`、`write_with_short_session`）；
3. 拆表运行日志安全落库（`write_sync_logs_v2_safe`）；
4. 通用限速器、失败重试器、进度节流上报器与跨盘目录递归遍历骨架（`TransferRateLimiter`、
   `TransferRetryPolicy`、`retry_transfer_op`、`TransferProgressTracker`、`collect_cloud_tree_files`）。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Callable, TypeVar

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.db.session import SessionLocal, is_lock_error
from app.models.sync_execution import SyncExecution

logger = logging.getLogger(__name__)
T = TypeVar("T")


def verify_copy_size(expected_size: int, remote_size: Any, *, before_delete: bool = False) -> None:
    """源大小已知时拒绝空文件。删源前还必须确认目标大小完全一致。"""
    if expected_size <= 0:
        return
    if remote_size is None:
        if before_delete:
            raise RuntimeError("无法确认目标文件大小，已保留源文件")
        return
    actual = int(remote_size)
    if actual <= 0:
        raise RuntimeError("目标文件大小为 0 字节，传输失败，已保留源文件")
    if before_delete and actual != expected_size:
        raise RuntimeError("目标文件大小与预期不一致，已保留源文件")


class SyncCancelled(Exception):
    def __init__(self, message: str = "cancelled"):
        super().__init__(message)
        self.message = message


class SyncCancelChecker:
    """周期性检查 `SyncExecution.cancel_requested_at` 的取消探针（默认 0.8s 节流）。"""

    def __init__(
        self,
        sync_execution_id: int,
        *,
        poll_interval_s: float = 0.8,
        session_factory: Callable[[], Any] | None = None,
    ):
        self.sync_execution_id = int(sync_execution_id)
        self._poll_interval_s = max(0.05, float(poll_interval_s))
        self._session_factory = session_factory
        self._cancelled = False
        self._message: str | None = None
        self._last_check_ts = 0.0

    @property
    def message(self) -> str | None:
        return self._message

    def is_cancelled(self) -> bool:
        if self._cancelled:
            return True
        now_ts = time.time()
        if now_ts - self._last_check_ts < self._poll_interval_s:
            return False
        self._last_check_ts = now_ts
        factory = self._session_factory or SessionLocal
        with factory() as rdb:
            row = (
                rdb.execute(
                    select(SyncExecution.cancel_requested_at, SyncExecution.cancel_message).where(
                        SyncExecution.id == self.sync_execution_id
                    )
                )
                .first()
            )
        if not row:
            return False
        cancel_requested_at, cancel_message = row
        if cancel_requested_at is None:
            return False
        self._cancelled = True
        self._message = str(cancel_message).strip() if cancel_message else None
        return True

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled():
            raise SyncCancelled(self._message or "cancelled")


def read_with_short_session(
    loader: Callable[[Any], T],
    *,
    session_factory: Callable[[], Any] | None = None,
) -> T:
    factory = session_factory or SessionLocal
    with factory() as db:
        return loader(db)


def lock_retry_sleep_seconds(
    attempt: int,
    *,
    base_backoff_s: float = 0.05,
    max_backoff_s: float = 0.5,
) -> float:
    sleep_s = float(base_backoff_s or 0.0) * (2 ** max(0, int(attempt) - 1))
    if max_backoff_s > 0:
        sleep_s = min(sleep_s, float(max_backoff_s))
    return max(0.0, sleep_s)


def write_with_short_session(
    writer: Callable[[Any], T],
    *,
    attempts: int = 6,
    base_backoff_s: float = 0.05,
    max_backoff_s: float = 0.5,
    session_factory: Callable[[], Any] | None = None,
) -> T:
    eff_attempts = max(1, int(attempts or 1))
    factory = session_factory or SessionLocal
    last_exc: Exception | None = None
    for attempt in range(1, eff_attempts + 1):
        with factory() as db:
            try:
                result = writer(db)
                db.commit()
                return result
            except Exception as exc:
                db.rollback()
                if attempt >= eff_attempts or not is_lock_error(exc):
                    raise
                last_exc = exc
        sleep_s = lock_retry_sleep_seconds(attempt, base_backoff_s=base_backoff_s, max_backoff_s=max_backoff_s)
        if sleep_s > 0:
            time.sleep(sleep_s)
    if last_exc is not None:
        raise last_exc
    raise OperationalError("sqlite write retry exhausted", None, None)


def write_sync_logs_v2_safe(
    sync_execution_id: int,
    run_log: str | None,
    *,
    session_factory: Callable[[], Any] | None = None,
) -> None:
    try:
        from app.services.execution_logs_v2 import persist_sync_execution_logs_v2

        factory = session_factory or SessionLocal
        with factory() as w:
            persist_sync_execution_logs_v2(w, sync_execution_id=int(sync_execution_id), run_log=run_log)
            w.commit()
    except Exception as exc:
        logger.debug("同步日志拆表 v2 写入跳过 sync_execution_id=%s err=%s", sync_execution_id, exc)


class TransferRateLimiter:
    """线程安全最小间隔控速器（用于跨盘列目录与传输限频）。"""

    def __init__(self, min_interval_s: float = 0.0) -> None:
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        if self._min_interval_s <= 0.0:
            return
        sleep_for = 0.0
        with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                sleep_for = self._next_allowed - now
                self._next_allowed += self._min_interval_s
            else:
                self._next_allowed = now + self._min_interval_s
        if sleep_for > 0.0:
            time.sleep(sleep_for)


@dataclass(frozen=True)
class TransferRetryPolicy:
    max_attempts: int = 3
    base_delay_s: float = 0.25
    max_delay_s: float = 4.0


def retry_transfer_op(
    op: Callable[[], T],
    *,
    policy: TransferRetryPolicy = TransferRetryPolicy(),
    should_retry: Callable[[Exception], bool] | None = None,
    cancel_checker: SyncCancelChecker | None = None,
) -> T:
    attempts = max(1, int(policy.max_attempts))
    for attempt in range(1, attempts + 1):
        if cancel_checker is not None:
            cancel_checker.raise_if_cancelled()
        try:
            return op()
        except SyncCancelled:
            raise
        except Exception as exc:
            if attempt >= attempts or (should_retry is not None and not should_retry(exc)):
                raise
            delay = min(policy.max_delay_s, policy.base_delay_s * (2 ** (attempt - 1)))
            if delay > 0:
                time.sleep(delay)
    raise RuntimeError("retry_transfer_op exhausted")


class TransferProgressTracker:
    """带最小时间间隔节流的通用进度上报器。"""

    def __init__(
        self,
        *,
        on_flush: Callable[[dict[str, Any]], None],
        min_flush_interval_s: float = 0.5,
    ) -> None:
        self._on_flush = on_flush
        self._min_flush_interval_s = max(0.0, float(min_flush_interval_s))
        self._last_flush = 0.0
        self.stats: dict[str, Any] = {
            "total_files": 0,
            "done_files": 0,
            "failed_files": 0,
            "skipped_files": 0,
            "total_bytes": 0,
            "done_bytes": 0,
        }

    def update(self, *, force: bool = False, **deltas: Any) -> None:
        for k, v in deltas.items():
            self.stats[k] = v
        now = time.monotonic()
        if force or (now - self._last_flush) >= self._min_flush_interval_s:
            self._last_flush = now
            self._on_flush(dict(self.stats))


def collect_cloud_tree_files(
    list_entries_fn: Callable[[str], list[dict[str, Any]]],
    root_path: str,
    *,
    max_depth: int = 4,
    max_files: int = 5000,
    rate_limiter: TransferRateLimiter | None = None,
    cancel_checker: SyncCancelChecker | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """通用跨盘目录树深度优先遍历，返回 `(files, total_bytes)`。"""
    files: list[dict[str, Any]] = []
    total_bytes = 0

    def _clean_path(raw: str) -> str:
        s = str(raw or "").strip().replace("\\", "/")
        while "//" in s:
            s = s.replace("//", "/")
        return "/" + s.strip("/") if s.strip("/") else "/"

    def _walk(path: str, prefix: str, depth: int) -> None:
        nonlocal total_bytes
        if depth > max_depth or len(files) >= max_files:
            return
        if cancel_checker is not None:
            cancel_checker.raise_if_cancelled()
        if rate_limiter is not None:
            rate_limiter.wait()
        for entry in list_entries_fn(path):
            if len(files) >= max_files:
                return
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            rel = f"{prefix}/{name}" if prefix else name
            if entry.get("is_dir"):
                _walk(_clean_path(f"{path}/{name}"), rel, depth + 1)
            else:
                size = int(entry.get("size") or 0)
                files.append({"rel": rel, "size": size, "fid": str(entry.get("fid") or "")})
                total_bytes += size

    _walk(_clean_path(root_path), "", 1)
    return files, total_bytes
