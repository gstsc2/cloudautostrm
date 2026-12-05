"""T2: 统一写门（write_gate）——收敛所有长任务/批量写库入口的心跳、持锁者溯源、撞锁退避与回滚清理。

设计原则：
1. 统一登记 `task_heartbeat.track_db_writer`（与可选 `start_task` / `heavy_write_slot`），
   确保 `GET /api/system/overview` 的 `queue.writer_holder` 在写库期间实时可见；
2. 禁止在 write_gate 内发起网络 I/O：当环境变量 `WRITE_GATE_STRICT_IO=1` 开启时，
   `app.core.http.http_request` 检测到当前线程处于 write_gate 内会立即打 WARNING 并记录 module/task；
3. 撞锁时在 `budget_s` 内按退避间隔 `db.rollback()` 后重试，超出 `budget_s` 抛出 `DBBusyError`
   （由全局异常处理器稳定映射为 HTTP 503 `DB_BUSY` + `Retry-After`）；
4. 退出时若发生异常，必然清理并 `db.rollback()`，杜绝 `PendingRollbackError` 污染连接池。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
import logging
import os
import threading
import time
from typing import Any, TypeVar

from sqlalchemy.orm import Session

from app.core.errors import DBBusyError
from app.db.session import is_lock_error
from app.services import task_heartbeat

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

_GATE_LOCAL = threading.local()


def _gate_stack() -> list[dict[str, Any]]:
    stack = getattr(_GATE_LOCAL, "stack", None)
    if stack is None:
        stack = []
        _GATE_LOCAL.stack = stack
    return stack


def current_write_gate() -> dict[str, Any] | None:
    """返回当前线程最内层活跃的 write_gate 元数据（未在门内时返回 None）。"""
    stack = _gate_stack()
    return stack[-1] if stack else None


def is_strict_io_enabled() -> bool:
    raw = str(os.getenv("WRITE_GATE_STRICT_IO", "") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def warn_if_io_in_write_gate(url: str, *, method: str = "GET") -> bool:
    """若开启 `WRITE_GATE_STRICT_IO=1` 且当前线程正处于 write_gate 内，打印 WARNING 告警。"""
    gate = current_write_gate()
    if gate is None or not is_strict_io_enabled():
        return False
    logger.warning(
        "WRITE_GATE_STRICT_IO: 检测到在写门事务内发起网络请求 module=%s task=%s method=%s url=%s",
        gate.get("module", "-"),
        gate.get("task", "-"),
        method,
        str(url or "")[:160],
    )
    return True


def _safe_rollback(db: Session, *, module: str, task: str) -> None:
    try:
        db.rollback()
    except Exception as exc:
        logger.debug("write_gate rollback failed module=%s task=%s err=%s", module, task, exc)


@contextmanager
def write_gate(
    db: Session,
    *,
    task: str,
    module: str,
    action: str | None = None,
    budget_s: float = 8.0,
    register_heartbeat: bool = True,
    use_heavy_slot: bool = False,
    rid: str | None = None,
    timeout_seconds: float | None = None,
) -> Iterator[Session]:
    """统一写门上下文管理器。

    用法：
        with write_gate(db, task="strm_rebuild", module="dl302_strm") as s:
            ...
            s.commit()
    """
    eff_module = str(module or "db")[:48]
    eff_task = str(task or "write")[:160]
    eff_action = str(action or task or "write")[:64]
    eff_budget = max(0.2, float(budget_s or 8.0))
    gate_meta = {
        "module": eff_module,
        "task": eff_task,
        "action": eff_action,
        "budget_s": eff_budget,
        "rid": rid,
        "entered_mono": time.monotonic(),
    }

    stack = _gate_stack()
    stack.append(gate_meta)
    try:
        with ExitStack() as exit_stack:
            if use_heavy_slot:
                exit_stack.enter_context(
                    task_heartbeat.heavy_write_slot(eff_module, eff_action, name=eff_task, rid=rid)
                )
            else:
                exit_stack.enter_context(task_heartbeat.track_db_writer(eff_module, eff_action, rid=rid))

            if register_heartbeat:
                hb_id = f"write_gate:{eff_module}:{eff_action}:{threading.get_ident()}"
                exit_stack.enter_context(
                    task_heartbeat.start_task(
                        hb_id,
                        kind="write_gate",
                        module=eff_module,
                        action=eff_action,
                        name=eff_task,
                        stage="write",
                        timeout_seconds=timeout_seconds or max(60.0, eff_budget * 4.0),
                    )
                )

            try:
                yield db
            except DBBusyError:
                _safe_rollback(db, module=eff_module, task=eff_task)
                raise
            except Exception as exc:
                _safe_rollback(db, module=eff_module, task=eff_task)
                if is_lock_error(exc):
                    holder = task_heartbeat.snapshot_writer_holder()
                    raise DBBusyError(
                        "系统正在整理/刷新，请稍后重试",
                        detail=f"module={eff_module} task={eff_task}",
                        retry_after=3,
                        writer_holder=holder,
                    ) from exc
                raise
    finally:
        if stack and stack[-1] is gate_meta:
            stack.pop()
        elif gate_meta in stack:
            stack.remove(gate_meta)


def run_in_write_gate(
    db: Session,
    fn: Callable[[], _T],
    *,
    task: str,
    module: str,
    action: str | None = None,
    budget_s: float = 8.0,
    base_delay: float = 0.25,
    register_heartbeat: bool = True,
    use_heavy_slot: bool = False,
    rid: str | None = None,
) -> _T:
    """在统一写门内执行短事务回调；撞锁自动 rollback + 退避重试，超出 budget_s 抛 DBBusyError（503）。"""
    eff_module = str(module or "db")[:48]
    eff_task = str(task or "write")[:160]
    eff_action = str(action or task or "write")[:64]
    eff_budget = max(0.1, float(budget_s or 8.0))
    deadline = time.monotonic() + eff_budget
    attempt = 0

    with ExitStack() as exit_stack:
        if use_heavy_slot:
            exit_stack.enter_context(
                task_heartbeat.heavy_write_slot(eff_module, eff_action, name=eff_task, rid=rid)
            )
        else:
            exit_stack.enter_context(task_heartbeat.track_db_writer(eff_module, eff_action, rid=rid))

        if register_heartbeat:
            hb_id = f"write_gate:{eff_module}:{eff_action}:{threading.get_ident()}"
            exit_stack.enter_context(
                task_heartbeat.start_task(
                    hb_id,
                    kind="write_gate",
                    module=eff_module,
                    action=eff_action,
                    name=eff_task,
                    stage="write",
                    timeout_seconds=max(60.0, eff_budget * 4.0),
                )
            )

        gate_meta = {
            "module": eff_module,
            "task": eff_task,
            "action": eff_action,
            "budget_s": eff_budget,
            "rid": rid,
            "entered_mono": time.monotonic(),
        }
        stack = _gate_stack()
        stack.append(gate_meta)
        try:
            while True:
                attempt += 1
                try:
                    return fn()
                except Exception as exc:
                    if not is_lock_error(exc):
                        _safe_rollback(db, module=eff_module, task=eff_task)
                        raise
                    _safe_rollback(db, module=eff_module, task=eff_task)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.02:
                        holder = task_heartbeat.snapshot_writer_holder()
                        logger.warning(
                            "write_gate budget exhausted module=%s task=%s rid=%s attempts=%s budget=%.2fs err=%s",
                            eff_module,
                            eff_task,
                            rid or "-",
                            attempt,
                            eff_budget,
                            exc,
                        )
                        raise DBBusyError(
                            "系统正在整理/刷新，请稍后重试",
                            detail=f"module={eff_module} task={eff_task} attempts={attempt}",
                            retry_after=3,
                            writer_holder=holder,
                        ) from exc
                    delay = min(remaining, max(0.05, float(base_delay) * min(attempt, 6)))
                    logger.warning(
                        "write_gate lock retry module=%s task=%s rid=%s attempt=%s delay=%.2fs remaining=%.2fs",
                        eff_module,
                        eff_task,
                        rid or "-",
                        attempt,
                        delay,
                        remaining,
                    )
                    time.sleep(delay)
        finally:
            if stack and stack[-1] is gate_meta:
                stack.pop()
            elif gate_meta in stack:
                stack.remove(gate_meta)


from app.core.http import register_io_guard as _register_io_guard  # noqa: E402

_register_io_guard(warn_if_io_in_write_gate)
