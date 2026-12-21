"""115 分享页 cookie 180s 进程内短缓存（按账号与代理隔离、失效自动回退）。"""

from __future__ import annotations

import threading
import time
from typing import Any

_SHARE_COOKIE_CACHE_TTL_SEC = 180.0
_SHARE_COOKIE_CACHE_MAX_ENTRIES = 256
_SHARE_COOKIE_CACHE_LOCK = threading.Lock()
_SHARE_COOKIE_CACHE: dict[tuple[str, str, str, str], tuple[float, dict[str, str]]] = {}


def clear_share_cookie_cache() -> None:
    with _SHARE_COOKIE_CACHE_LOCK:
        _SHARE_COOKIE_CACHE.clear()


def make_cookie_cache_key(
    adapter: Any, share_code: str, receive_code: str = ""
) -> tuple[str, str, str, str]:
    acct_scope = str(getattr(adapter, "account_name", "") or "").strip() or f"inst:{id(adapter)}"
    proxy_scope = str(getattr(adapter, "proxy_url", "") or "").strip()
    return (acct_scope, proxy_scope, str(share_code or ""), str(receive_code or ""))


def get_cached_share_cookies(key: tuple[str, str, str, str]) -> dict[str, str] | None:
    now = time.monotonic()
    with _SHARE_COOKIE_CACHE_LOCK:
        hit = _SHARE_COOKIE_CACHE.get(key)
        if hit is None:
            return None
        exp, saved = hit
        if exp > now and saved:
            return dict(saved)
        _SHARE_COOKIE_CACHE.pop(key, None)
        return None


def set_cached_share_cookies(key: tuple[str, str, str, str], cookies: dict[str, str]) -> None:
    if not cookies:
        return
    now = time.monotonic()
    with _SHARE_COOKIE_CACHE_LOCK:
        if len(_SHARE_COOKIE_CACHE) >= _SHARE_COOKIE_CACHE_MAX_ENTRIES:
            for k in [k for k, (e, _) in _SHARE_COOKIE_CACHE.items() if e <= now]:
                _SHARE_COOKIE_CACHE.pop(k, None)
            while len(_SHARE_COOKIE_CACHE) >= _SHARE_COOKIE_CACHE_MAX_ENTRIES:
                _SHARE_COOKIE_CACHE.pop(next(iter(_SHARE_COOKIE_CACHE)), None)
        _SHARE_COOKIE_CACHE[key] = (now + _SHARE_COOKIE_CACHE_TTL_SEC, dict(cookies))


def evict_cached_share_cookies(key: tuple[str, str, str, str]) -> None:
    with _SHARE_COOKIE_CACHE_LOCK:
        _SHARE_COOKIE_CACHE.pop(key, None)
