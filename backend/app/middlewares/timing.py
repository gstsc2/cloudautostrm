from __future__ import annotations

import logging
import time
import uuid

from app.core.metrics import metrics_store
from app.core.net_safety import resolve_client_ip, sanitize_query_string
from app.db.session import is_lock_error


class TimingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        access_logger = logging.getLogger("app.access")

        start = time.perf_counter()
        method = str(scope.get("method") or "")
        path = str(scope.get("path") or "")
        key = f"{method} {path}"
        query_string = scope.get("query_string") or b""
        query = sanitize_query_string(query_string.decode("latin-1") if query_string else "-")
        headers = list(scope.get("headers") or [])

        rid: str | None = None
        xff: str | None = None
        xri: str | None = None
        for k, v in headers:
            lk = (k or b"").lower()
            if rid is None and lk == b"x-request-id":
                rid = (v or b"").decode("latin-1").strip()[:128]
            elif xff is None and lk == b"x-forwarded-for":
                xff = (v or b"").decode("latin-1").strip()[:512]
            elif xri is None and lk == b"x-real-ip":
                xri = (v or b"").decode("latin-1").strip()[:128]

        if not rid:
            rid = uuid.uuid4().hex[:12]

        # R2-76: 暴露 rid 到 request.state，供全局异常处理器 / DB_BUSY 日志归因
        scope_state = scope.setdefault("state", {})
        if isinstance(scope_state, dict):
            scope_state["rid"] = rid

        peer_ip = ""
        client = scope.get("client")
        if isinstance(client, (list, tuple)) and client:
            peer_ip = str(client[0] or "")
        client_ip = resolve_client_ip(peer_ip, xff, xri)

        status_code = 0
        # R2-66: 进入 /api/ 请求即打印 start 行（跳过高频 /api/health 探活），避免挂死请求无痕
        if path.startswith("/api/") and path != "/api/health":
            access_logger.info(
                "rid=%s start method=%s path=%s query=%s client_ip=%s",
                rid,
                method,
                path,
                query,
                client_ip,
            )

        async def send_wrapper(message):
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status") or 0)
                ttfb_ms = (time.perf_counter() - start) * 1000.0
                out_headers = list(message.get("headers") or [])
                out_headers = [
                    (k, v)
                    for (k, v) in out_headers
                    if (k or b"").lower() not in {b"x-response-time-ms", b"x-request-id"}
                ]
                out_headers.append((b"x-response-time-ms", f"{ttfb_ms:.2f}".encode("ascii")))
                out_headers.append((b"x-request-id", rid.encode("ascii", "ignore") or b"-"))
                message["headers"] = out_headers
            if message.get("type") == "http.response.body" and not message.get("more_body", False):
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                metrics_store.record(key, elapsed_ms)
                access_logger.info(
                    "rid=%s method=%s path=%s query=%s status=%s cost_ms=%.2f client_ip=%s",
                    rid,
                    method,
                    path,
                    query,
                    status_code,
                    elapsed_ms,
                    client_ip,
                )
                # R2-66: 超过 5 秒的慢请求追加 slow 告警行，便于直接定位瓶颈/卡死
                if elapsed_ms >= 5000.0:
                    access_logger.warning(
                        "rid=%s slow method=%s path=%s query=%s status=%s cost_ms=%.2f client_ip=%s",
                        rid,
                        method,
                        path,
                        query,
                        status_code,
                        elapsed_ms,
                        client_ip,
                    )
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            # R2-71: 与外层 ServerErrorMiddleware -> http_error_handler 保持状态码一致
            # （锁冲突由 http_error_handler 映射为 503 DB_BUSY，不再误记为 500）
            resolved_status = status_code or (
                503
                if is_lock_error(exc)
                else int(getattr(exc, "http_status", None) or getattr(exc, "status_code", None) or 500)
            )
            if resolved_status == 503:
                access_logger.warning(
                    "rid=%s method=%s path=%s query=%s status=503 cost_ms=%.2f client_ip=%s exc=%s",
                    rid,
                    method,
                    path,
                    query,
                    elapsed_ms,
                    client_ip,
                    type(exc).__name__,
                )
            else:
                access_logger.exception(
                    "rid=%s method=%s path=%s query=%s status=%s cost_ms=%.2f client_ip=%s",
                    rid,
                    method,
                    path,
                    query,
                    resolved_status,
                    elapsed_ms,
                    client_ip,
                )
            raise
