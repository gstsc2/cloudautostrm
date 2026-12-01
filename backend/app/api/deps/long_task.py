"""T13: 长任务路由统一装饰器 `@long_task`。

职责：
1. 自动登记 `task_heartbeat.start_task` 与 `track_db_writer`（或 `heavy_write_slot`），
   确保执行期间 `/api/operation-logs/running` 与 `overview.queue.writer_holder` 实时可见；
2. 捕获 `DBBusyError` 或底层 SQLite/MySQL 锁异常，安全 rollback 后统一映射为 503 `DB_BUSY` + `Retry-After`；
3. 自动写 `operation_logs`（含 `rid` 与耗时 `duration_ms`），保持原路由响应结构 100% 向后兼容。
"""

from __future__ import annotations

from contextlib import ExitStack
import functools
import inspect
import logging
import time
from typing import Any, Callable, TypeVar, get_type_hints

from app.core.errors import DBBusyError
from app.db.session import is_lock_error
from app.services import operation_logs, task_heartbeat

logger = logging.getLogger(__name__)
_F = TypeVar("_F", bound=Callable[..., Any])


def _extract_rid(kwargs: dict[str, Any]) -> str | None:
    req = kwargs.get("request")
    if req is None:
        return None
    rid = getattr(getattr(req, "state", None), "rid", None)
    if rid:
        return str(rid)
    headers = getattr(req, "headers", None)
    if headers is not None:
        hdr_rid = headers.get("x-request-id")
        if hdr_rid:
            return str(hdr_rid)
    return None


def long_task(
    *,
    module: str,
    action: str,
    budget_s: float = 180.0,
    use_heavy_slot: bool = False,
    record_oplog: bool = True,
    task_name: str | None = None,
) -> Callable[[_F], _F]:
    """标记并托管同步长任务路由的统一装饰器。"""
    eff_module = str(module or "system")[:48]
    eff_action = str(action or "run")[:64]
    eff_timeout = max(10.0, float(budget_s or 180.0))

    def decorator(fn: _F) -> _F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            rid = _extract_rid(kwargs)
            db = kwargs.get("db")
            hb_id = f"long_task:{eff_module}:{eff_action}:{rid or int(time.monotonic() * 1000)}"
            display_name = task_name or f"{eff_module}.{eff_action}"
            t0 = time.monotonic()
            status_val = "success"
            err_text: str | None = None

            with ExitStack() as stack:
                if use_heavy_slot:
                    stack.enter_context(
                        task_heartbeat.heavy_write_slot(eff_module, eff_action, name=display_name, rid=rid)
                    )
                else:
                    stack.enter_context(task_heartbeat.track_db_writer(eff_module, eff_action, rid=rid))
                stack.enter_context(
                    task_heartbeat.start_task(
                        hb_id,
                        kind="long_task",
                        module=eff_module,
                        action=eff_action,
                        name=display_name,
                        stage=eff_action,
                        progress="正在执行",
                        timeout_seconds=eff_timeout,
                    )
                )
                try:
                    return fn(*args, **kwargs)
                except DBBusyError as exc:
                    status_val = "failed"
                    err_text = str(exc.message or "DB_BUSY")
                    if db is not None:
                        try:
                            db.rollback()
                        except Exception as rb_exc:
                            logger.debug("long_task rollback failed module=%s err=%s", eff_module, rb_exc)
                    raise
                except Exception as exc:
                    status_val = "failed"
                    err_text = str(getattr(exc, "message", None) or exc)[:500]
                    if is_lock_error(exc):
                        if db is not None:
                            try:
                                db.rollback()
                            except Exception as rb_exc:
                                logger.debug("long_task lock rollback failed module=%s err=%s", eff_module, rb_exc)
                        holder = task_heartbeat.snapshot_writer_holder()
                        raise DBBusyError(
                            "系统正在整理/刷新，请稍后重试",
                            detail=f"module={eff_module} action={eff_action} rid={rid or '-'}",
                            retry_after=3,
                            writer_holder=holder,
                        ) from exc
                    raise
                finally:
                    elapsed_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    if record_oplog:
                        try:
                            operation_logs.write_operation_log(
                                None,
                                module=eff_module,
                                action=eff_action,
                                status=status_val,
                                trigger="manual",
                                target_type="route",
                                target_id=rid,
                                target_name=display_name,
                                summary=f"{display_name} {'完成' if status_val == 'success' else '失败'}（{elapsed_ms} ms）",
                                detail={
                                    "rid": rid,
                                    "duration_ms": elapsed_ms,
                                    "elapsed_ms": elapsed_ms,
                                    "stage": eff_action,
                                    "long_task": True,
                                },
                                error_message=err_text,
                                duration_ms=elapsed_ms,
                            )
                        except Exception as log_exc:
                            logger.debug("long_task oplog write failed module=%s err=%s", eff_module, log_exc)

        # FastAPI 依赖解析会读取包装函数的 __signature__ / __annotations__；
        # 若原路由文件启用了 `from __future__ import annotations`，必须用原函数的全局命名空间求值注解，
        # 避免 FastAPI 在 long_task 模块命名空间里解析 ForwardRef('Request') 报错。
        try:
            resolved_hints = get_type_hints(fn, include_extras=True)
            sig = inspect.signature(fn)
            new_params = [
                p.replace(annotation=resolved_hints.get(p.name, p.annotation))
                for p in sig.parameters.values()
            ]
            ret_ann = resolved_hints.get("return", sig.return_annotation)
            wrapper.__signature__ = sig.replace(parameters=new_params, return_annotation=ret_ann)  # type: ignore[attr-defined]
            wrapper.__annotations__ = dict(resolved_hints)
        except Exception as sig_exc:
            logger.debug("long_task resolve signature skipped fn=%s err=%s", getattr(fn, "__name__", ""), sig_exc)

        setattr(wrapper, "__long_task_managed__", True)
        setattr(wrapper, "__long_task_meta__", {"module": eff_module, "action": eff_action, "budget_s": eff_timeout})
        return wrapper  # type: ignore[return-value]

    return decorator
