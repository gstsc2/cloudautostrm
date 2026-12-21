from __future__ import annotations

from collections import deque
import logging
import threading
import time
from typing import Any, Callable

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette import status

from app.core.error_catalog import lookup_error
from app.core.errors import AccountWriteBusyError, ApiError, DBBusyError, ExternalWritesFrozenError


logger = logging.getLogger(__name__)

_unknown_error_logger: Callable[..., Any] | None = None
_writer_holder_provider: Callable[[], dict[str, Any] | None] | None = None

_UNHANDLED_5XX_WINDOW_SECONDS = 86400.0
_UNHANDLED_5XX_MAXLEN = 4096
_unhandled_5xx_lock = threading.Lock()
_unhandled_5xx_timestamps: deque[float] = deque(maxlen=_UNHANDLED_5XX_MAXLEN)


def _prune_unhandled_5xx_locked(now: float) -> None:
    cutoff = now - _UNHANDLED_5XX_WINDOW_SECONDS
    while _unhandled_5xx_timestamps and _unhandled_5xx_timestamps[0] < cutoff:
        _unhandled_5xx_timestamps.popleft()


def record_unhandled_5xx(now: float | None = None) -> None:
    """记录一次未捕获 500 INTERNAL_ERROR 时间戳（纯内存有界滑窗，零 DB 访问、零跨层依赖）。"""
    ts = time.monotonic() if now is None else float(now)
    with _unhandled_5xx_lock:
        _unhandled_5xx_timestamps.append(ts)
        _prune_unhandled_5xx_locked(ts)


def count_unhandled_5xx_24h(now: float | None = None) -> int:
    """返回近 24 小时未捕获 500 计数（O(1) 均摊惰性清理，排除 409/503 业务忙）。"""
    ts = time.monotonic() if now is None else float(now)
    with _unhandled_5xx_lock:
        _prune_unhandled_5xx_locked(ts)
        return len(_unhandled_5xx_timestamps)


def reset_unhandled_5xx_stats() -> None:
    """清空未捕获 500 滑窗计数（用于测试隔离）。"""
    with _unhandled_5xx_lock:
        _unhandled_5xx_timestamps.clear()


def register_unknown_error_logger(fn: Callable[..., Any] | None) -> None:
    """注册未知错误码操作日志写入回调（由 services/operation_logs 在加载期注册，避免 core 反向依赖 services）。"""
    global _unknown_error_logger
    _unknown_error_logger = fn


def register_writer_holder_provider(fn: Callable[[], dict[str, Any] | None] | None) -> None:
    """注册 DB 写锁持有者快照回调（由 services/task_heartbeat 在加载期注册，避免 core 反向依赖 services）。"""
    global _writer_holder_provider
    _writer_holder_provider = fn


def _request_rid(request: Request | None) -> str | None:
    if request is None:
        return None
    rid = getattr(getattr(request, "state", None), "rid", None)
    if rid:
        return str(rid)
    hdr = request.headers.get("x-request-id") if getattr(request, "headers", None) is not None else None
    return str(hdr) if hdr else None


def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    rid = _request_rid(request)
    info = lookup_error(exc.code, fallback_message=exc.message)
    if info.get("unknown"):
        logger.warning("Unknown API error code=%s rid=%s msg=%s", exc.code, rid or "-", exc.message)
        err_logger = _unknown_error_logger
        if err_logger is not None:
            try:
                err_logger(code=exc.code, rid=rid, message=exc.message)
            except Exception as log_exc:
                logger.debug("unknown error code oplog skipped: %s", log_exc)
    if exc.http_status >= 500 and not isinstance(exc, DBBusyError):
        logger.error("API error: %s rid=%s", exc.code, rid or "-", exc_info=True)
    headers: dict[str, str] | None = None
    if isinstance(exc, DBBusyError):
        headers = {"Retry-After": str(getattr(exc, "retry_after", 3) or 3)}
    return JSONResponse(
        status_code=exc.http_status,
        content={
            "code": info["code"],
            "message": info["message"],
            "hint": info["hint"],
            "retryable": info["retryable"],
            "doc": info["doc"],
            "rid": rid,
            "detail": exc.detail,
        },
        headers=headers,
    )


def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    rid = _request_rid(request)
    info = lookup_error("VALIDATION_ERROR")
    safe_errors: list[dict[str, object]] = []
    for err in exc.errors():
        loc = [str(part) for part in (err.get("loc") or ())]
        safe_errors.append(
            {
                "loc": loc,
                "type": str(err.get("type") or "value_error"),
                "msg": str(err.get("msg") or "参数校验失败"),
            }
        )
    logger.warning("Request validation error rid=%s: %s", rid or "-", safe_errors)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "code": "VALIDATION_ERROR",
            "message": "请求参数错误",
            "hint": info["hint"],
            "retryable": False,
            "rid": rid,
            "detail": safe_errors,
        },
    )


def http_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # R2-65 / R2-66 / R2-74 / R2-76 / T14: 数据库写锁冲突快速返回 503 DB_BUSY + 明确提示，并输出 rid / path / writer_holder 便于归因
    from app.db.session import is_lock_error

    rid = _request_rid(request)
    if isinstance(exc, ExternalWritesFrozenError):
        info = lookup_error(
            "EXTERNAL_WRITES_FROZEN",
            fallback_message=str(exc) or "系统正处于备份恢复只读保护状态，暂不允许执行外部写入",
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "code": info["code"],
                "message": str(exc) or info["message"],
                "hint": info["hint"],
                "retryable": True,
                "doc": info["doc"],
                "rid": rid,
                "detail": None,
            },
        )
    if isinstance(exc, AccountWriteBusyError):
        info = lookup_error("ACCOUNT_WRITE_BUSY", fallback_message=str(exc) or "同账号写入任务正在进行中，请稍后重试")
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "code": info["code"],
                "message": str(exc) or info["message"],
                "hint": info["hint"],
                "retryable": True,
                "doc": info["doc"],
                "rid": rid,
                "detail": None,
            },
        )
    if is_lock_error(exc):
        from app.core.net_safety import redact_access_path

        method = getattr(request, "method", "-") if request is not None else "-"
        raw_path = request.url.path if request is not None and getattr(request, "url", None) else "-"
        path = redact_access_path(raw_path) or "-"
        provider = _writer_holder_provider
        holder = provider() if provider is not None else None
        holder_desc = (
            f"{holder['module']}.{holder['action']} ({holder['elapsed_seconds']}s)"
            if isinstance(holder, dict)
            else "unknown"
        )
        logger.warning(
            "Database busy/locked rid=%s method=%s path=%s writer_holder=%s err=%s",
            rid or "-",
            method,
            path,
            holder_desc,
            exc,
        )
        info = lookup_error("DB_BUSY", fallback_message="系统正在整理/刷新，请稍后重试")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "code": "DB_BUSY",
                "message": info["message"],
                "hint": info["hint"],
                "retryable": True,
                "doc": info["doc"],
                "rid": rid,
            },
            headers={"Retry-After": "3"},
        )
    record_unhandled_5xx()
    logger.error("Unhandled exception rid=%s", rid or "-", exc_info=True)
    info = lookup_error("INTERNAL_ERROR", fallback_message="服务器内部错误")
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "code": "INTERNAL_ERROR",
            "message": info["message"],
            "hint": info["hint"],
            "retryable": True,
            "rid": rid,
        },
    )
