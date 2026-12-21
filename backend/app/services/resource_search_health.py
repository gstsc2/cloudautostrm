"""US-P1-07 / US-P0-02 / US-P1-04: 搜索源健康探活（反伪绿、有界并发、统一代理与中性非熔断保护）。"""

from __future__ import annotations

from concurrent.futures import CancelledError
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
import math
import re
import threading
import time
from typing import Any

import requests
from cachetools import TTLCache
from sqlalchemy.orm import Session

from app.core import net_safety
from app.core.outbound import build_proxies, load_outbound_proxy_config
from app.core.subscription_http import needs_local_dns, safe_fetch
from app.services.outbound_probe_coordinator import (
    CircuitOpenError,
    NeutralProbeError,
    OutboundBusyError,
    outbound_probe_coordinator,
)
from app.services.resource_search_builtin import probe_builtin_or_feed_provider_health
from app.services.resource_search_dispatch import extract_provider_failure_meta
from app.services.resource_search_providers import (
    CloudSaverClient,
    ProviderResult,
    SearchProvider,
    _clamped_timeout,
    _resolve_re0_proxies,
    _sanitize_provider_error,
    is_cloudflare_challenge_response,
    iter_providers,
    looks_like_cookie_header,
    resolve_juying_proxies,
)

DEFAULT_HEALTH_PROBE_BUDGET_SEC = 12.0

_health_cache = TTLCache(maxsize=1, ttl=60)
_health_lock = threading.Lock()
_health_generation = 0


def clear_health_cache():
    global _health_generation
    with _health_lock:
        _health_cache.clear()
        _health_generation += 1


def _cached_health(key):
    with _health_lock:
        hit = _health_cache.get(key)
    if hit is None:
        return None
    snapshot = deepcopy(hit)
    for item in snapshot["items"]:
        state = item["circuit_state"], item["consecutive_failures"]
        _attach_circuit_fields(item, item["key"])
        if state != (item["circuit_state"], item["consecutive_failures"]):
            return None
    snapshot["outbound_probes"] = outbound_probe_coordinator.stats()
    return snapshot


def _attach_circuit_fields(entry: dict[str, Any], source_key: str) -> None:
    st = outbound_probe_coordinator.get_source_status(source_key)
    entry["circuit_state"] = st["state"]
    entry["cooldown_remaining_s"] = st["cooldown_remaining_s"]
    entry["consecutive_failures"] = st["consecutive_failures"]
    entry["cooldown_reason"] = st["cooldown_reason"]


def _probe_retry_after(resp: Any) -> float:
    hdrs = getattr(resp, "headers", None)
    if hdrs and hasattr(hdrs, "get"):
        raw = hdrs.get("Retry-After") or hdrs.get("retry-after")
        if raw is not None:
            try:
                return max(1.0, float(str(raw).strip()))
            except (TypeError, ValueError):
                return 60.0
    return 60.0


def _check_unconfigured(key: str, cfg: dict[str, Any]) -> str | None:
    server = str(cfg.get("server") or "").strip().rstrip("/")
    token = str(cfg.get("token") or "").strip()
    username = str(cfg.get("username") or "").strip()
    password = str(cfg.get("password") or "").strip()
    if key == "cloudsaver":
        if not server:
            return "未配置服务地址"
        if not (token or (username and password)):
            return "未配置 CloudSaver 账号密码或令牌"
        return None
    if key == "pansou":
        return None if server else "未配置服务地址"
    if key == "juying":
        return None if token else "未配置聚影 API Key"
    if key == "re0":
        return None if token else "未配置 RE0 Cookie 或 API Key"
    if key == "torznab":
        if not server:
            return "未配置 Torznab 服务地址"
        return None
    if key == "magnet_rss":
        raw_feeds = str(cfg.get("server") or "").strip()
        first_url = next(
            (u.strip() for u in re.split(r"[\r\n,;]+", raw_feeds) if u.strip().lower().startswith(("http://", "https://"))),
            "",
        )
        return None if first_url else "未配置磁力 RSS 地址"
    return None


def _handle_simple_http_status(
    resp: Any,
    *,
    label: str,
    entry: dict[str, Any],
    probe_failure_cls: type[Exception],
    auth_error_msg: str,
    body_bytes: bytes | None = None,
) -> None:
    code = int(getattr(resp, "status_code", 0) or 0)
    if code == 429:
        raise probe_failure_cls(
            ProviderResult(error=f"{label} 触发频率限制（HTTP 429）", error_class="RateLimited"),
            status_code=429,
            retry_after_seconds=_probe_retry_after(resp),
        )
    if code >= 500:
        raise probe_failure_cls(
            ProviderResult(error=f"{label} 服务暂时不可用（HTTP {code}）", error_class="HTTPError"),
            status_code=code,
        )
    if is_cloudflare_challenge_response(resp, body_bytes=body_bytes):
        entry["ok"] = False
        entry["error"] = f"{label} 触发安全验证拦截，请检查代理或凭据"
        entry["error_class"] = "CloudflareChallenge"
        return
    if code in (401, 403):
        entry["ok"] = False
        entry["error"] = auth_error_msg
        entry["error_class"] = "AuthFailed"
        return
    if code >= 400 or code < 200:
        entry["ok"] = False
        entry["error"] = f"{label} 接口返回异常（HTTP {code}）"
        entry["error_class"] = "InvalidResponse"
        return
    entry["ok"] = True
    entry["message"] = "连接正常"


def _probe_single_provider_inner(
    provider: SearchProvider,
    cfg: dict[str, Any],
    entry: dict[str, Any],
    *,
    db: Session | None,
    outbound_cfg: dict[str, Any],
    force: bool,
    cancel_event: Any,
    probe_failure_cls: type[Exception],
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()
    key = provider.key
    if key == "cloudsaver":
        server = str(cfg.get("server") or "").strip().rstrip("/")
        token = str(cfg.get("token") or "").strip()
        username = str(cfg.get("username") or "").strip()
        password = str(cfg.get("password") or "")
        health_url = f"{server}/api/health"
        proxies = build_proxies("subreq", target_url=health_url, override_cfg=outbound_cfg)

        def chk() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()

        logged_in = False

        def login():
            nonlocal logged_in
            logged_in = True
            cs = CloudSaverClient(server, proxies=proxies)
            cs.set_auth(username=username, password=password)
            result = cs.login(timeout=_clamped_timeout((3.05, 5.0), cfg, max_read=5.0), check_active=chk)
            fresh = str(result.get("token") or "").strip()
            if result.get("success") and fresh:
                return fresh
            entry["error"] = "CloudSaver 登录失败，请检查账号和密码"
            raise NeutralProbeError(entry["error"], error_class="AuthFailed" if result.get("auth_error") else "InvalidResponse")

        def probe(url):
            chk()
            return net_safety.safe_http_request_bounded(
                requests, "GET", url, headers={"Authorization": f"Bearer {token}"}, proxies=proxies,
                max_bytes=2 * 1024 * 1024, max_redirects=0,
                timeout=_clamped_timeout((3.05, 10.0), cfg, max_read=10.0),
                allow_loopback=None, resolve_dns=needs_local_dns(url, proxies),
            )

        token = token or login()
        for url in (health_url, f"{server}/api/channel", f"{server}/api/search?keyword=test"):
            resp, body = probe(url)
            if resp.status_code == 401 and username and password and not logged_in:
                token = login()
                resp, body = probe(url)
            if resp.status_code != 404:
                break

        _handle_simple_http_status(
            resp, label="CloudSaver", entry=entry, probe_failure_cls=probe_failure_cls,
            auth_error_msg="CloudSaver 认证失败，请检查账号密码或令牌",
            body_bytes=body,
        )
    elif key == "pansou":
        server = str(cfg.get("server") or "").strip().rstrip("/")
        url = f"{server}/"
        proxies = build_proxies("subreq", target_url=url, override_cfg=outbound_cfg)
        resp, body = net_safety.safe_http_request_bounded(
            requests, "GET", url, proxies=proxies, max_bytes=2 * 1024 * 1024, max_redirects=0,
            timeout=5, allow_loopback=None, resolve_dns=needs_local_dns(url, proxies),
        )
        _handle_simple_http_status(
            resp, label="PanSou", entry=entry, probe_failure_cls=probe_failure_cls,
            auth_error_msg="PanSou 接口拒绝访问（HTTP 401/403）",
            body_bytes=body,
        )
    elif key == "juying":
        server = str(cfg.get("server") or "https://www.jying.top").strip().rstrip("/") or "https://www.jying.top"
        token = str(cfg.get("token") or "").strip()
        app_id = str(cfg.get("username") or "").strip()
        proxies = resolve_juying_proxies(server, override_cfg=outbound_cfg)
        net_safety.validate_outbound_url(server, resolve_dns=needs_local_dns(server, proxies))
        hdrs = {"X-App-Id": app_id, "X-App-Key": token} if app_id else {"X-API-Key": token}
        if app_id:
            probe_url = f"{server}/api/dev/search/aggregate/"
            params: dict[str, Any] = {"q": "沙丘", "source": "all", "local_limit": 1, "pansou_limit": 1}
        else:
            probe_url = f"{server}/api/read/v1/movies/"
            params = {"q": "沙丘", "page_size": 1}
        resp = safe_fetch(probe_url, params=params, headers=hdrs, proxies=proxies, timeout=6, max_bytes=2 * 1024 * 1024)
        _handle_simple_http_status(
            resp, label="聚影", entry=entry, probe_failure_cls=probe_failure_cls,
            auth_error_msg="聚影 API Key 无效或已撤销",
        )
    elif key == "re0":
        server = str(cfg.get("server") or "https://re0.me").strip().rstrip("/") or "https://re0.me"
        token = str(cfg.get("token") or "").strip()
        proxies = _resolve_re0_proxies(server, override_cfg=outbound_cfg)
        net_safety.validate_outbound_url(server, resolve_dns=needs_local_dns(server, proxies))
        hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        if looks_like_cookie_header(token):
            hdrs["Cookie"] = token
            resp = safe_fetch(f"{server}/search", params={"tab": "media", "query": "test", "page": 1}, headers=hdrs, proxies=proxies, timeout=8, max_bytes=2 * 1024 * 1024)
        else:
            hdrs["X-API-Key"] = token
            hdrs["Authorization"] = f"Bearer {token}"
            resp = safe_fetch(f"{server}/api/open/ping", headers=hdrs, proxies=proxies, timeout=8, max_bytes=2 * 1024 * 1024)
        if is_cloudflare_challenge_response(resp):
            entry["ok"] = False
            entry["error"] = "触发 Cloudflare 安全验证或地区 IP 限制，请配置代理并更新 Cookie"
            entry["error_class"] = "CloudflareChallenge"
        else:
            _handle_simple_http_status(
                resp, label="RE0", entry=entry, probe_failure_cls=probe_failure_cls,
                auth_error_msg="RE0 凭据无效或已过期",
            )
    elif key == "tg_user":
        from app.services.telegram_user_monitor import probe_user_monitor_connectivity

        scope_mode = str(cfg.get("server") or "monitored").strip().lower()
        probe_res = probe_user_monitor_connectivity(db, scope=scope_mode, force=bool(force))
        entry["configured"] = bool(probe_res.get("configured", True))
        entry["ok"] = bool(probe_res.get("ok"))
        entry["mode"] = probe_res.get("mode")
        entry["monitored_count"] = int(probe_res.get("monitored_count") or 0)
        if entry["ok"]:
            entry["message"] = str(probe_res.get("message") or "已就绪")
        else:
            mode_val = str(probe_res.get("mode") or "")
            err_val = str(probe_res.get("error") or "Telegram 个人号检索不可用")
            if mode_val == "flood_wait":
                raise probe_failure_cls(
                    ProviderResult(error=err_val, error_class="RateLimited"),
                    retry_after_seconds=float(probe_res.get("flood_wait_seconds") or 60.0),
                )
            if mode_val == "connect_error":
                raise probe_failure_cls(ProviderResult(error=err_val, error_class="TelegramConnectError"))
            entry["error"] = err_val
    else:
        failure = probe_builtin_or_feed_provider_health(provider, cfg, entry)
        if failure:
            sc, ra = extract_provider_failure_meta(failure)
            raise probe_failure_cls(failure, status_code=sc, retry_after_seconds=ra)

    if not entry.get("ok"):
        raise NeutralProbeError(str(entry.get("error") or "不可用"), error_class=str(entry.get("error_class") or ""))


def probe_resource_search_health_impl(
    db: Session | None,
    *,
    force: bool = False,
    cancel_event: Any = None,
    ensure_default_sources_fn: Any,
    loads_fn: Any,
    circuit_fail_threshold: int,
    probe_failure_cls: type[Exception],
    budget_seconds: float = DEFAULT_HEALTH_PROBE_BUDGET_SEC,
) -> dict[str, Any]:
    """有界并发逐源探活，严格反伪绿且绝不在失败时反向洗白熔断器。"""
    from app.db.session import SessionLocal

    global _health_generation
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()
    with _health_lock:
        generation = _health_generation
    with (nullcontext(db) if db is not None else SessionLocal()) as rdb:
        bind = rdb.get_bind()
        outbound_cfg = load_outbound_proxy_config(rdb)
        sources = {
            k: (bool(row.enabled), loads_fn(row.config_json or ""))
            for k, row in ensure_default_sources_fn(rdb).items()
        }

    # Never retain raw credentials in cache keys. Include proxy and disabled
    # entries as the response also describes their configured state.
    signature = json.dumps([sources, outbound_cfg], sort_keys=True, default=str).encode()
    key = (bind, hashlib.sha256(signature).digest())
    if not force:
        hit = _cached_health(key)
        if hit is not None:
            return hit
    else:
        # A probe started before a manual refresh must not overwrite it.
        with _health_lock:
            _health_cache.clear()
            _health_generation += 1
            generation = _health_generation
    providers = list(iter_providers())
    entries_by_idx: dict[int, dict[str, Any]] = {}
    probe_tasks: list[tuple[int, SearchProvider, dict[str, Any], dict[str, Any]]] = []
    probe_deadline = time.monotonic() + max(2.0, float(budget_seconds or DEFAULT_HEALTH_PROBE_BUDGET_SEC))

    for idx, provider in enumerate(providers):
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        enabled, cfg = sources[provider.key]
        cfg = dict(cfg, _outbound_proxy_cfg=outbound_cfg, _cancel_event=cancel_event, _deadline=probe_deadline)
        entry: dict[str, Any] = {
            "key": provider.key,
            "display_name": provider.display_name,
            "enabled": enabled,
            "configured": True,
            "ok": False,
            "latency_ms": None,
            "error": None,
        }
        entries_by_idx[idx] = entry
        if not enabled:
            entry["error"] = "已停用"
            _attach_circuit_fields(entry, provider.key)
            continue
        unconf_err = _check_unconfigured(provider.key, cfg)
        if unconf_err:
            entry["configured"] = False
            entry["error"] = unconf_err
            _attach_circuit_fields(entry, provider.key)
            continue
        probe_tasks.append((idx, provider, cfg, entry))

    def _run_one(provider: SearchProvider, cfg: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        # 并发子线程严禁共享调用方 db Session；tg_user 传入 None 使用自有短会话
        task_db = None if len(probe_tasks) > 1 else db
        try:
            rem = max(0.0, probe_deadline - time.monotonic())
            outbound_probe_coordinator.execute(
                domain="search_health",
                source_key=provider.key,
                request_key=f"health:{provider.key}",
                single_flight=False,
                timeout_seconds=rem,
                failure_threshold=circuit_fail_threshold,
                force_half_open=bool(force),
                fn=lambda: _probe_single_provider_inner(
                    provider,
                    cfg,
                    entry,
                    db=task_db,
                    outbound_cfg=outbound_cfg,
                    force=force,
                    cancel_event=cancel_event,
                    probe_failure_cls=probe_failure_cls,
                ),
                cancel_event=cancel_event,
            )
        except CancelledError:
            raise
        except CircuitOpenError as ce:
            rem_s = max(1, int(math.ceil(ce.remaining_seconds)))
            entry["ok"] = False
            entry["error"] = ce.reason if "出站代理" in ce.reason else f"熔断冷却中 · 剩余 {rem_s}s"
            entry["message"] = entry["error"]
            entry["error_class"] = "CircuitOpen"
        except OutboundBusyError:
            entry["ok"] = False
            entry["error"] = "健康探测总耗时已到上限"
            entry["error_class"] = "Busy"
        except NeutralProbeError as ne:
            entry["ok"] = False
            entry["error"] = entry.get("error") or str(ne) or "不可用"
            if ne.error_class and not entry.get("error_class"):
                entry["error_class"] = ne.error_class
        except probe_failure_cls as pf:
            entry["ok"] = False
            entry["error"] = pf.result.error
            if pf.result.error_class:
                entry["error_class"] = pf.result.error_class
        except Exception as exc:
            entry["ok"] = False
            err_msg, err_cls, _dbg = _sanitize_provider_error(provider.display_name, exc, key=provider.key)
            entry["error"] = err_msg
            entry["error_class"] = err_cls
        entry["latency_ms"] = int((time.monotonic() - started) * 1000)
        entry.setdefault("message", entry.get("error") or ("连接正常" if entry["ok"] else "不可用"))
        _attach_circuit_fields(entry, provider.key)
        return entry

    if len(probe_tasks) == 1:
        _idx, p, c, e = probe_tasks[0]
        _run_one(p, c, e)
    elif probe_tasks:
        outcomes = outbound_probe_coordinator.map_bounded(
            domain="search_health",
            tasks=[(p.key, lambda p=p, c=c, e=e: _run_one(p, c, e)) for _i, p, c, e in probe_tasks],
            timeout_seconds=max(0.1, probe_deadline - time.monotonic()),
            wrap_execute=False,
            cancel_event=cancel_event,
        )
        for task_pos, (_oidx, _val, fut_exc) in enumerate(outcomes):
            if fut_exc is not None:
                _idx, p, _c, original = probe_tasks[task_pos]
                # Late workers still own the original dict.
                e = entries_by_idx[_idx] = dict(original)
                e["error_class"] = "Busy"
                e["ok"] = False
                e["error"] = "健康探测超时，请稍后重试" if isinstance(fut_exc, TimeoutError) else _sanitize_provider_error(p.display_name, fut_exc, key=p.key)[0]
                e.setdefault("message", e["error"])
                _attach_circuit_fields(e, p.key)

    items = [entries_by_idx[i] for i in range(len(providers))]
    for it in items:
        it.setdefault("message", it.get("error") or ("连接正常" if it.get("ok") else "未启用"))
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()
    snapshot = {
        "sources": items,
        "items": items,
        "enabled_count": sum(1 for x in items if x.get("enabled")),
        "healthy_count": sum(1 for x in items if x.get("enabled") and x.get("ok")),
        "outbound_probes": outbound_probe_coordinator.stats(),
    }
    if not any(item.get("error_class") == "Busy" for item in items):
        with _health_lock:
            if generation == _health_generation:
                _health_cache[key] = deepcopy(snapshot)
    return snapshot
