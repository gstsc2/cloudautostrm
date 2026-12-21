"""v2.61.0 Batch A1: Shell ↔ Core 内部回环请求鉴权原语（零 app.services 依赖）。

规则：
1. 强制校验 TCP 对端地址属于本机回环（127.0.0.1 / ::1 / localhost / testclient）；
2. 回环与 UDS 均强制使用非空 CORE_INTERNAL_TOKEN。
"""

from __future__ import annotations

import hmac
import os

from fastapi import Request

from app.core.errors import forbidden
from app.core.net_safety import is_verified_local_uds_scope

CORE_INTERNAL_TOKEN_HEADER = "X-Core-Internal-Token"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


def get_core_internal_token() -> str:
    """实时读取环境变量 CORE_INTERNAL_TOKEN，支持测试期 monkeypatch 即时生效。"""
    return str(os.getenv("CORE_INTERNAL_TOKEN", "") or "").strip()


def build_internal_auth_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构造 Shell ↔ Core 内部回环请求头（CORE_INTERNAL_TOKEN 非空时自动注入 X-Core-Internal-Token）。"""
    headers: dict[str, str] = dict(extra) if extra else {}
    token = get_core_internal_token()
    if token:
        headers[CORE_INTERNAL_TOKEN_HEADER] = token
    return headers


def verify_internal_loopback_request(request: Request) -> None:
    """校验内部协同请求来自本机回环或本机 UDS，并校验 X-Core-Internal-Token。"""
    host = str(getattr(getattr(request, "client", None), "host", "") or "").strip().lower()
    is_loopback = host in _LOOPBACK_HOSTS
    is_uds = (not is_loopback) and is_verified_local_uds_scope(getattr(request, "scope", None))
    if not is_loopback and not is_uds:
        raise forbidden("AUTH_FORBIDDEN", "仅允许本机回环调用")

    expected = get_core_internal_token()
    if not expected:
        raise forbidden("AUTH_FORBIDDEN", "内部协同缺少有效令牌")
    raw_headers = getattr(request, "headers", None)
    provided = ""
    if raw_headers is not None:
        val = raw_headers.get(CORE_INTERNAL_TOKEN_HEADER)
        if val is None:
            val = raw_headers.get(CORE_INTERNAL_TOKEN_HEADER.lower())
        provided = str(val or "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise forbidden("AUTH_FORBIDDEN", "内部协同令牌无效")
