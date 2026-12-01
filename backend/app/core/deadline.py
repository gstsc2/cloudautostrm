"""T3: 可中断单次任务预算执行器（ThreadPoolExecutor(max_workers=1) + future.result(timeout)）。"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import logging
import time
from typing import TypeVar

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def remaining_seconds(deadline_mono: float | None, *, minimum: float = 0.0) -> float:
    """计算距离 deadline_mono 的剩余秒数；无 deadline 时返回一个足够大的默认预算。"""
    if deadline_mono is None:
        return max(minimum, 3600.0)
    return max(minimum, float(deadline_mono) - time.monotonic())


def run_with_deadline(
    fn: Callable[[], _T],
    *,
    deadline_mono: float,
    on_timeout: Callable[[], None] | None = None,
) -> tuple[_T | None, str | None]:
    """在单线程执行器内运行 `fn`，超出 `deadline_mono` 立即返回 `(None, "deadline_exceeded")` 并丢弃结果。

    调用方不会因底层阻塞 I/O 或死循环而被卡住。
    """
    rem = float(deadline_mono) - time.monotonic()
    if rem <= 0.0:
        if callable(on_timeout):
            try:
                on_timeout()
            except Exception as exc:
                logger.debug("run_with_deadline on_timeout callback failed: %s", exc)
        return None, "deadline_exceeded"

    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deadline")
    fut = pool.submit(fn)
    try:
        result = fut.result(timeout=rem)
        pool.shutdown(wait=False, cancel_futures=False)
        return result, None
    except FuturesTimeoutError:
        fut.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
        if callable(on_timeout):
            try:
                on_timeout()
            except Exception as exc:
                logger.debug("run_with_deadline on_timeout callback failed: %s", exc)
        return None, "deadline_exceeded"
    except Exception:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
