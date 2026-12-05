"""R2-55: 统一出站 HTTP 请求封装（默认显式 timeout、Session 复用、可选 SSRF 校验）。"""

from __future__ import annotations

import logging
from typing import Any, Callable

import requests

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 3.05
DEFAULT_READ_TIMEOUT = 15.0
DEFAULT_HTTP_TIMEOUT: tuple[float, float] = (DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT)
DEFAULT_USER_AGENT = "cloudautostrm/2.8"

_SHARED_SESSION = requests.Session()
_SHARED_SESSION.headers.setdefault("User-Agent", DEFAULT_USER_AGENT)
_io_guard: Callable[..., Any] | None = None


def register_io_guard(fn: Callable[..., Any] | None) -> None:
    """注册写门内网络 I/O 监测钩子（由 services/write_gate 在加载期注册，避免 core 反向依赖 services）。"""
    global _io_guard
    _io_guard = fn


def http_request(
    method: str,
    url: str,
    *,
    timeout: float | tuple[float, float] | None = None,
    validate_url: bool = False,
    allow_private: bool = True,
    session: requests.Session | None = None,
    **kwargs: Any,
) -> requests.Response:
    """统一执行 HTTP 请求，保证永远带有显式 timeout，防止上游挂死工作线程。"""
    guard = _io_guard
    if guard is not None:
        guard(url, method=str(method or "GET").upper())
    if validate_url:
        from app.core.net_safety import validate_outbound_url

        validate_outbound_url(url, allow_private_networks=allow_private)
    eff_timeout = DEFAULT_HTTP_TIMEOUT if timeout is None else timeout
    sess = session or _SHARED_SESSION
    return sess.request(method=str(method or "GET").upper(), url=url, timeout=eff_timeout, **kwargs)


def http_get(url: str, **kwargs: Any) -> requests.Response:
    return http_request("GET", url, **kwargs)


def http_post(url: str, **kwargs: Any) -> requests.Response:
    return http_request("POST", url, **kwargs)
