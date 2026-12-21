from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ApiError(Exception):
    code: str
    message: str
    http_status: int = 400
    detail: str | None = None

    def __str__(self) -> str:
        return self.message or self.code


class AccountWriteBusyError(RuntimeError):
    """同账号同/重叠目录写协调锁等待超时。"""


class ExternalWritesFrozenError(RuntimeError):
    """系统处于整代备份恢复切换未就绪或首写冻结只读态时拒绝外部存储写入。"""


class DBBusyError(ApiError):
    """T2: 写门（write_gate）撞锁或超过预算时抛出的标准异常，固定映射 HTTP 503 + Retry-After。"""

    def __init__(
        self,
        message: str = "系统正在整理/刷新，请稍后重试",
        *,
        detail: str | None = None,
        retry_after: int = 3,
        writer_holder: dict | None = None,
    ) -> None:
        super().__init__(code="DB_BUSY", message=message, http_status=503, detail=detail)
        self.retry_after = max(1, int(retry_after or 3))
        self.writer_holder = writer_holder


def bad_request(code: str, message: str, detail: str | None = None) -> ApiError:
    return ApiError(code=code, message=message, http_status=400, detail=detail)


def unauthorized(code: str, message: str, detail: str | None = None) -> ApiError:
    return ApiError(code=code, message=message, http_status=401, detail=detail)


def forbidden(code: str, message: str, detail: str | None = None) -> ApiError:
    return ApiError(code=code, message=message, http_status=403, detail=detail)


def not_found(code: str, message: str, detail: str | None = None) -> ApiError:
    return ApiError(code=code, message=message, http_status=404, detail=detail)


def conflict(code: str, message: str, detail: str | None = None) -> ApiError:
    return ApiError(code=code, message=message, http_status=409, detail=detail)
