"""订阅及其下游客户端共用的有界 HTTP 入口。"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urljoin

import requests

from app.core import net_safety
from app.core.net_safety import is_same_origin, url_origin


_PUBLIC_ORIGINS = {("https", host, 443) for host in (
    "api.tmdb.org", "api.themoviedb.org", "m.douban.com", "www.douban.com", "movie.douban.com",
)}


def needs_local_dns(url, proxies):
    # 只信任固定 HTTPS 源和当前目标实际选中的代理，跳转后重新判断。
    return url_origin(url) not in _PUBLIC_ORIGINS and not requests.utils.select_proxy(url, proxies or {})


@dataclass
class FetchTrace:
    status: int | None = None
    raw_count: int = 0


_trace = ContextVar[FetchTrace | None]("subscription_http", default=None)


@contextmanager
def trace_fetch():
    trace = FetchTrace()
    token = _trace.set(trace)
    try:
        yield trace
    finally:
        _trace.reset(token)


def count_raw(entries):
    if trace := _trace.get():
        trace.raw_count = max(trace.raw_count, len(entries))


def propagate_trace(status: int | None, raw_count: int = 0) -> None:
    if trace := _trace.get():
        if status is not None:
            trace.status = status
        if raw_count:
            trace.raw_count = max(trace.raw_count, int(raw_count))


def check_envelope(data):
    if not isinstance(data, dict) or data.get("success") is False or data.get("is_mock_data"):
        raise ValueError("上游返回异常或占位数据")


def checked_list(data, *keys):
    check_envelope(data)
    for key in keys:
        if isinstance(data.get(key), list):
            entries = data[key]
            count_raw(entries)
            return entries
    raise ValueError("上游缺少有效列表 " + "/".join(keys))


def safe_fetch(url, *, session=requests, method="GET", redirects=0, allow_loopback=None, **kwargs):
    """每跳重新校验。首跳 allow_loopback 跟随全局配置，跨源重定向强禁私网与回环且仅保留 User-Agent。"""
    trace = _trace.get()
    if trace:
        trace.status = None
        trace.raw_count = 0
    proxies = dict(getattr(session, "proxies", None) or {})
    proxies.update(kwargs.get("proxies") or {})
    if proxies:
        kwargs["proxies"] = proxies
    hop_allow_loopback = allow_loopback
    for hop in range(redirects + 1):
        response, body = net_safety.safe_http_request_bounded(
            session, method, url, max_redirects=0, return_redirect=True, allow_loopback=hop_allow_loopback,
            resolve_dns=needs_local_dns(url, proxies), **kwargs
        )
        status = getattr(response, "status_code", 200)
        if trace:
            trace.status = status
        if status not in (301, 302, 303, 307, 308):
            if isinstance(response, requests.Response):
                response._content = body
                response._content_consumed = True
            return response
        location = response.headers.get("Location") or response.headers.get("location")
        if not location or hop == redirects or method != "GET":
            raise ValueError(f"拒绝订阅源重定向（HTTP {status}）")
        target = urljoin(url, location)
        kwargs.pop("params", None)
        if not is_same_origin(url, target):
            session = requests
            # 允许用户配置内网/回环源，但绝不授权远端通过跨源跳转选择内网或回环目标。
            kwargs["allow_private_networks"] = False
            hop_allow_loopback = False
            headers = dict(kwargs.get("headers") or {})
            kwargs["headers"] = {k: v for k, v in headers.items() if k.lower() == "user-agent"}
            kwargs.pop("cookies", None)
            kwargs.pop("auth", None)
        url = target
