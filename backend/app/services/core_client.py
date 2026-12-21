"""开源控制面调用核心边车的统一门面，隔离外置、内置和缺少核心的运行环境。"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import importlib.util
import logging
import os
import time
from types import SimpleNamespace
from typing import Any, Literal, NoReturn
from urllib.parse import quote

import requests
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.core.internal_token import build_internal_auth_headers
from app.core.path_utils import escape_like as _escape_like_pattern
from app.core.playback_contract import DL2_DRIVE_SPECS
from app.core.settings import settings
from app.services.playback_sync import is_control_with_split_playback, invalidate_runtime_generation
from app.services.core_rpc import _raise_from_core_response, _extract_health_error

logger = logging.getLogger(__name__)

CoreMode = Literal["external", "inprocess", "absent"]
_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})


def get_core_base_url() -> str:
    """获取核心边车内部基址：优先 CORE_BASE_URL，回退 PLAYBACK_INTERNAL_URL / settings.playback_internal_url。"""
    raw = str(os.getenv("CORE_BASE_URL") or os.getenv("PLAYBACK_INTERNAL_URL") or getattr(settings, "playback_internal_url", "") or "").strip()
    return raw.rstrip("/")


def is_local_core_available() -> bool:
    """判断本进程内是否存在可用的核心播放引擎（支持 CORE_FORCE_ABSENT 模拟无核心场景）。"""
    if str(os.getenv("CORE_FORCE_ABSENT") or "").strip().lower() in _TRUTHY_ENV:
        return False
    return importlib.util.find_spec("app.services.dl2_redirect") is not None


def get_core_mode() -> CoreMode:
    """判定当前核心引擎模式：external | inprocess | absent。"""
    if str(os.getenv("CORE_BASE_URL") or "").strip() or is_control_with_split_playback():
        return "external"
    return "inprocess" if is_local_core_available() else "absent"


def raise_core_unavailable(feature: str = "播放与 CAS 核心服务") -> NoReturn:
    """在核心边车缺失时抛出统一 HTTP 503 + CORE_ENGINE_UNAVAILABLE 错误。"""
    label = str(feature or "播放与 CAS 核心服务").strip() or "播放与 CAS 核心服务"
    raise ApiError(code="CORE_ENGINE_UNAVAILABLE", message=f"{label}不可用：未检测到 cloudautostrm-core 核心边车服务", http_status=503)


def require_inprocess(feature="副本任务"):
    if get_core_mode() != "inprocess":
        raise_core_unavailable(feature)


def require_core_available(feature: str = "播放与 CAS 核心服务") -> None:
    """校验核心引擎可用（external 或 inprocess），absent 态立即抛 503 CORE_ENGINE_UNAVAILABLE。"""
    if get_core_mode() == "absent":
        raise_core_unavailable(feature)


def _core_request(
    method: str, path: str, *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: tuple[float, float] | float = (0.6, 3.0),
) -> requests.Response:
    """统一核心边车内部回环 HTTP 请求：强制禁系统代理、自动注入 X-Core-Internal-Token、零 DB 会话占用。"""
    url = f"{get_core_base_url()}/{str(path or '').lstrip('/')}"
    verb = str(method or "GET").strip().upper()
    kwargs: dict[str, Any] = {
        "headers": build_internal_auth_headers(),
        "proxies": {"http": "", "https": ""}, "allow_redirects": False,
    }
    if json_body is not None:
        kwargs["json"] = json_body
    if params is not None:
        kwargs["params"] = params
    if verb == "GET":
        return requests.get(url, timeout=timeout, **kwargs)
    if verb == "POST":
        return requests.post(url, timeout=timeout, **kwargs)
    return requests.request(verb, url, timeout=timeout, **kwargs)


def _core_json_call(
    method: str, path: str, *, feature: str,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: tuple[float, float] | float = (0.8, 15.0),
) -> dict[str, Any]:
    try:
        resp = _core_request(method, path, json_body=json_body, params=params, timeout=timeout)
    except Exception as exc:
        raise ApiError(
            code="CORE_ENGINE_UNAVAILABLE",
            message=f"{feature}失败：无法连接核心边车服务（{str(exc)[:100]}）",
            http_status=503,
        ) from exc
    if not (200 <= resp.status_code < 300):
        _raise_from_core_response(resp, feature=feature)
    try:
        data = resp.json() if resp.content else {}
    except (TypeError, ValueError) as exc:
        raise ApiError(
            code="CORE_ENGINE_UNAVAILABLE",
            message=f"{feature}失败：核心边车返回非法 JSON 响应",
            http_status=503,
        ) from exc
    return data if isinstance(data, dict) else {}


def probe_core_health(*, timeout: float = 2.0) -> dict[str, Any]:
    """探测核心引擎健康态（external 走 /api/dl2/internal/health，inprocess 构造本地等价快照，absent 返回 state='absent'）。"""
    mode = get_core_mode()
    if mode == "absent":
        return {
            "mode": "absent",
            "available": False,
            "ok": False,
            "reachable": False,
            "state": "absent",
            "error": "CORE_ENGINE_UNAVAILABLE",
        }

    if mode == "inprocess":
        from app.extensions.runtime.drive_op import playback_probe_shield
        from app.services import dl2_redirect, uds_control_service
        from app.services.edge_gateway import snapshot_edge_gateway_telemetry
        from app.services.playback_sync import get_app_role, playback_state_watcher

        dl2_on = bool(dl2_redirect.is_dl2_enabled())
        dp_metrics = uds_control_service.fetch_dataplane_metrics(timeout=min(1.5, float(timeout)))
        if uds_control_service.get_dataplane_admin_addr() and not dp_metrics.get("ok"):
            return {**dp_metrics, "mode": mode, "state": "unavailable", "reachable": False}
        rp_status = dp_metrics.get("reverse_proxy") if isinstance(dp_metrics.get("reverse_proxy"), dict) else {
            "enabled": False,
            "running": False,
            "listeners": [],
            "engine": "go-dataplane",
        }
        rp_enabled = bool(rp_status.get("enabled"))
        rp_listeners = rp_status.get("listeners") or []
        rp_listening_cnt = sum(1 for item in rp_listeners if bool(item.get("listening")))
        rp_err = str(rp_status.get("last_error") or "").strip()
        rp_ok = (not rp_enabled) or ((not rp_err) and (len(rp_listeners) == 0 or rp_listening_cnt == len(rp_listeners)))
        is_ok = bool(dl2_on and rp_ok)
        data: dict[str, Any] = {
            "ok": is_ok,
            "role": get_app_role(),
            "dl2_enabled": dl2_on,
            "drive_count": len(DL2_DRIVE_SPECS),
            "reverse_proxy": rp_status,
            "dataplane": dp_metrics.get("dataplane") or {},
            "probe_shield": playback_probe_shield.stats(),
            "watcher": playback_state_watcher.status(),
            "edge_gateway": snapshot_edge_gateway_telemetry(),
        }
        detail_err = None if is_ok else _extract_health_error(data)
        return {
            "mode": "inprocess",
            "available": True,
            "ok": is_ok,
            "reachable": True,
            "state": "ok" if is_ok else "degraded",
            "latency_ms": 0,
            "data": data,
            **({"error": detail_err} if detail_err else {}),
        }

    t0 = time.monotonic()
    try:
        resp = _core_request("GET", "/api/dl2/internal/health", timeout=(min(1.0, float(timeout)), float(timeout)))
        latency_ms = int((time.monotonic() - t0) * 1000)
        data = resp.json() if resp.status_code == 200 and resp.content else None
        if not isinstance(data, dict):
            return {
                "mode": "external",
                "available": False,
                "ok": False,
                "reachable": False,
                "state": "unreachable",
                "latency_ms": latency_ms,
                "error": "invalid_json_payload" if resp.status_code == 200 else f"HTTP {resp.status_code}",
            }
        is_ok = data.get("ok") is True
        detail_err = None if is_ok else _extract_health_error(data)
        return {
            "mode": "external",
            "available": True,
            "ok": is_ok,
            "reachable": True,
            "state": "ok" if is_ok else "degraded",
            "latency_ms": latency_ms,
            "data": data,
            **({"error": detail_err} if detail_err else {}),
        }
    except Exception as exc:
        return {
            "mode": "external",
            "available": False,
            "ok": False,
            "reachable": False,
            "state": "unreachable",
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": str(exc)[:140],
        }


def fetch_core_stats(*, timeout: float = 1.5) -> dict[str, Any]:
    """获取核心引擎运行时统计快照（external 走 /api/dl2/internal/stats，inprocess 走本地快照，absent 返回 available=False）。"""
    mode = get_core_mode()
    if mode == "absent":
        return {"source": "absent", "available": False}

    if mode == "inprocess":
        from app.services.playback_sync import fetch_playback_stats_snapshot
        from app.services.uds_control_service import get_dataplane_admin_addr
        return {**fetch_playback_stats_snapshot(timeout=timeout), "source": "go_dataplane" if get_dataplane_admin_addr() else "local"}

    try:
        resp = _core_request(
            "GET",
            "/api/dl2/internal/stats",
            timeout=(min(0.8, float(timeout)), float(timeout)),
        )
        if resp.status_code != 200:
            return {"source": "unreachable", "available": False, "error": f"HTTP {resp.status_code}"}
        data = resp.json() if resp.content else {}
        if isinstance(data, dict):
            return {"available": True, **data, "source": "playback_process"}
        return {"source": "unreachable", "available": False, "error": "invalid_json_payload"}
    except Exception as exc:
        return {"source": "unreachable", "available": False, "error": str(exc)[:140]}


def notify_core_sync(
    *,
    reload_reverse_proxy: bool = False,
    clear_dl2_cache: bool = False,
    clear_head_cache: bool = False,
    accel_only: bool = False,
    account_id: int | None = None,
    drive_type: str | None = None,
    account_name: str | None = None,
    old_account_name: str | None = None,
    account_deleted: bool = False,
    invalidate_accounts: bool = False,
    accounts: list[dict[str, Any]] | None = None,
    return_detail: bool = True,
) -> bool | dict[str, Any]:
    """通知核心引擎执行配置/账号/缓存失效同步（absent 态安全降级返回 skipped 不抛错）。"""
    mode = get_core_mode()
    if mode == "absent":
        if not return_detail:
            return False
        return {
            "ok": False,
            "mode": "absent",
            "skipped": True,
            "reason": "CORE_ENGINE_UNAVAILABLE",
        }

    if mode == "inprocess":
        from app.services.playback_sync import apply_local_playback_invalidation

        local_res = apply_local_playback_invalidation(
            reload_reverse_proxy=reload_reverse_proxy,
            clear_dl2_cache=clear_dl2_cache,
            clear_head_cache=clear_head_cache,
            accel_only=accel_only,
            account_id=account_id,
            drive_type=drive_type,
            account_name=account_name,
            old_account_name=old_account_name,
            account_deleted=account_deleted,
            invalidate_accounts=invalidate_accounts,
            accounts=accounts,
        )
        if not return_detail:
            return bool(local_res.get("ok", True))
        return {**local_res, "mode": "inprocess"}

    payload: dict[str, Any] = {
        "reload_reverse_proxy": bool(reload_reverse_proxy),
        "clear_dl2_cache": bool(clear_dl2_cache),
        "clear_head_cache": bool(clear_head_cache),
        "accel_only": bool(accel_only),
        "account_id": int(account_id) if account_id is not None else None,
        "drive_type": str(drive_type or "").strip() or None,
        "account_name": str(account_name or "").strip() or None,
        "old_account_name": str(old_account_name or "").strip() or None,
        "account_deleted": bool(account_deleted),
        "invalidate_accounts": bool(invalidate_accounts),
        "accounts": list(accounts) if accounts else None,
    }
    read_timeout = 15.0 if reload_reverse_proxy else (3.0 if clear_head_cache else 1.5)
    if clear_dl2_cache and invalidate_accounts:
        read_timeout = max(read_timeout, 5.0)  # Snapshot push plus live Go metrics.
    try:
        resp = _core_request(
            "POST",
            "/api/dl2/internal/sync",
            json_body=payload,
            timeout=(0.6, read_timeout),
        )
        ok = 200 <= resp.status_code < 300
        data = resp.json() if (ok and resp.content) else {}
        if not ok or not isinstance(data, dict):
            return {"ok": False, "mode": "external", "error": f"HTTP {resp.status_code}"} if return_detail else False
        accepted = data.get("ok") is True and data.get("applied", True) is True
        return {**data, "ok": accepted, "mode": "external"} if return_detail else accepted
    except Exception as exc:
        logger.warning("core_client notify_core_sync failed: %s", exc)
        if not return_detail:
            return False
        return {"ok": False, "mode": "external", "error": str(exc)[:140]}


def is_dl2_enabled_runtime() -> bool:
    """读取运行时 /dl2/ 开关（零核心模块依赖，absent 态固定返回 False）。"""
    if get_core_mode() == "absent":
        return False
    env_val = os.getenv("DL2_ENABLED")
    if env_val is not None:
        return env_val.strip().lower() not in {"0", "false", "no", "off", ""}
    return bool(getattr(settings, "dl2_enabled", True))


def _coerce_priority_override(raw: int | str | None) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw).strip().lower()
    if not text:
        return None
    if text.lstrip("-").isdigit():
        return int(text)
    from app.extensions.runtime.drive_op import PRIORITY_BACKGROUND, PRIORITY_INTERACTIVE, PRIORITY_PLAYBACK

    if text in {"background", "bg", "low"}:
        return PRIORITY_BACKGROUND
    if text in {"interactive", "normal"}:
        return PRIORITY_INTERACTIVE
    if text in {"playback", "realtime", "rt", "high", "foreground"}:
        return PRIORITY_PLAYBACK
    return None


def submit_prewarm(
    urls: list[str],
    *,
    sync: bool = False,
    pacing_seconds: float = 0.45,
    max_workers: int = 1,
    trigger: str = "strm",
    force_in_testing: bool = False,
) -> dict[str, Any]:
    """向 Core 提交 /dl2/ 直链预热（external 走 /internal/v1/prewarm，inprocess 本地执行，absent 返回 skipped）。"""
    mode = get_core_mode()
    if mode == "absent":
        return {
            "ok": False,
            "skipped": True,
            "warmed": 0,
            "reason": "CORE_ENGINE_UNAVAILABLE",
        }

    url_list = [str(u or "").strip() for u in (urls or []) if str(u or "").strip()]
    if not url_list:
        return {"ok": True, "skipped": True, "warmed": 0}

    if mode == "external":
        read_timeout = 60.0 if sync else 2.0
        try:
            resp = _core_request(
                "POST",
                "/internal/v1/prewarm",
                json_body={
                    "urls": url_list,
                    "sync": bool(sync),
                    "pacing_seconds": float(pacing_seconds),
                    "max_workers": int(max_workers),
                    "trigger": str(trigger or "strm"),
                    "force_in_testing": bool(force_in_testing),
                },
                timeout=(0.6, read_timeout),
            )
            if 200 <= resp.status_code < 300:
                data = resp.json() if resp.content else {}
                if isinstance(data, dict):
                    return {**data, "mode": "external"}
                return {"ok": True, "skipped": False, "warmed": 0, "mode": "external"}
            return {
                "ok": False,
                "skipped": False,
                "warmed": 0,
                "mode": "external",
                "error": f"HTTP {resp.status_code}",
            }
        except Exception as exc:
            logger.debug("core_client submit_prewarm external failed: %s", exc)
            return {
                "ok": False,
                "skipped": False,
                "warmed": 0,
                "mode": "external",
                "error": str(exc)[:140],
            }

    from app.services import dl2_redirect as _dl2
    from app.services.dl2_redirect_parts import prewarm as dl2_prewarm

    if (
        (os.getenv("XXM_TESTING") == "1" and not force_in_testing)
        or not dl2_prewarm.is_dl2_enabled()
        or not dl2_prewarm.is_dl2_prewarm_enabled()
    ):
        return {"ok": True, "skipped": True, "warmed": 0, "mode": "inprocess"}

    targets = dl2_prewarm.extract_dl2_prewarm_targets(url_list)
    if not targets:
        return {"ok": True, "skipped": True, "warmed": 0, "mode": "inprocess"}

    if sync:
        acquired = False
        with _dl2._PREWARM_INFLIGHT_LOCK:
            if not _dl2._PREWARM_INFLIGHT:
                _dl2._PREWARM_INFLIGHT = True
                acquired = True
        if not acquired:
            return {"ok": True, "skipped": True, "warmed": 0, "mode": "inprocess"}
        try:
            warmed = int(
                dl2_prewarm.prewarm_dl2_targets_sync(
                    targets,
                    pacing_seconds=float(pacing_seconds),
                    max_workers=int(max_workers),
                )
                or 0
            )
            return {"ok": True, "skipped": False, "warmed": warmed, "mode": "inprocess"}
        finally:
            with _dl2._PREWARM_INFLIGHT_LOCK:
                _dl2._PREWARM_INFLIGHT = False

    queued_cnt = int(
        dl2_prewarm.prewarm_dl2_urls_async(
            url_list,
            trigger=str(trigger or "strm"),
            force_in_testing=bool(force_in_testing),
        )
        or 0
    )
    return {"ok": True, "queued": queued_cnt > 0, "targets": queued_cnt, "mode": "inprocess"}


def resolve_direct_link(
    drive_key: str,
    path: str,
    *,
    db: Session | None = None,
    user_agent: str = "",
    nocache: bool = False,
    is_head: bool = False,
    already_decoded: bool = False,
    hint_fid: str | None = None,
    hint_pick_code: str = "",
    hint_account_id: int | None = None,
    hint_trusted: bool = False,
    strict_account_id: int | None = None,
    priority_override: int | str | None = None,
) -> dict[str, Any]:
    """统一网盘直链解析门面（external 走 /internal/v1/resolve，inprocess 走本地短会话，absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("网盘直链解析")

    dkey = str(drive_key or "").strip().lower()
    if mode == "external":
        resp = _core_request(
            "POST",
            "/internal/v1/resolve",
            json_body={
                "drive_key": dkey,
                "path": str(path or ""),
                "user_agent": str(user_agent or ""),
                "nocache": bool(nocache),
                "is_head": bool(is_head),
                "already_decoded": bool(already_decoded),
                "hint_fid": hint_fid,
                "hint_pick_code": str(hint_pick_code or ""),
                "hint_account_id": hint_account_id,
                "hint_trusted": bool(hint_trusted),
                "strict_account_id": strict_account_id,
                "priority_override": priority_override,
            },
            timeout=(1.0, 20.0),
        )
        data: dict[str, Any] = {}
        try:
            parsed = resp.json() if resp.content else {}
            if isinstance(parsed, dict):
                data = parsed
        except (TypeError, ValueError) as exc:
            logger.debug("core_client resolve_direct_link json parse failed: %s", exc)
        if resp.status_code != 200:
            err_code = str(data.get("code") or "CORE_ENGINE_UNAVAILABLE")
            err_msg = str(data.get("message") or f"核心直链解析失败（HTTP {resp.status_code}）")
            raise ApiError(code=err_code, message=err_msg, http_status=resp.status_code, detail=data.get("detail"))
        raw_pairs = data.get("upstream_headers") or []
        hdr_pairs: list[tuple[str, str]] = []
        for pair in raw_pairs:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2 and str(pair[0]).strip():
                hdr_pairs.append((str(pair[0]), str(pair[1])))
        headers_map = dict(data.get("headers") or {})
        if not headers_map and hdr_pairs:
            headers_map = {k: v for k, v in hdr_pairs}
        return {
            "url": str(data.get("url") or ""),
            "upstream_headers": tuple(hdr_pairs),
            "headers": headers_map,
            "account_id": int(data.get("account_id") or 0),
            "drive_key": str(data.get("drive_key") or dkey),
            "resolved_drive_key": str(data.get("resolved_drive_key") or dkey),
            "file_size": int(data.get("file_size") or 0),
            "cache_state": str(data.get("cache_state") or ""),
            "resolve_ms": float(data.get("resolve_ms") or 0.0),
            "hop_ms": float(data.get("hop_ms") or 0.0),
        }

    from app.db.session import session_scope
    from app.extensions.runtime.drive_op import drive_op_priority
    from app.services.dl2_redirect import resolve_for_redirect

    eff_prio = _coerce_priority_override(priority_override)

    def _run_with_sess(sess: Session) -> tuple[Any, str, float, float]:
        kwargs: dict[str, Any] = {
            "user_agent": str(user_agent or ""),
            "nocache": bool(nocache),
            "is_head": bool(is_head),
            "already_decoded": bool(already_decoded),
            "hint_fid": hint_fid,
            "hint_pick_code": str(hint_pick_code or ""),
            "hint_account_id": hint_account_id,
            "hint_trusted": bool(hint_trusted),
            "strict_account_id": strict_account_id,
            "priority_override": eff_prio,
        }
        if eff_prio is not None:
            with drive_op_priority(eff_prio):
                return resolve_for_redirect(sess, dkey, path, **kwargs)
        return resolve_for_redirect(sess, dkey, path, **kwargs)

    if db is not None:
        link, cache_state, resolve_ms, hop_ms = _run_with_sess(db)
    else:
        with session_scope(auto_commit=False) as short_db:
            link, cache_state, resolve_ms, hop_ms = _run_with_sess(short_db)

    raw_hdrs = getattr(link, "upstream_headers", None)
    if raw_hdrs is None:
        raw_hdrs = getattr(link, "headers", None)
    if isinstance(raw_hdrs, dict):
        hdr_pairs = [(str(k), str(v)) for k, v in raw_hdrs.items() if str(k).strip()]
    else:
        hdr_pairs = [(str(k), str(v)) for k, v in (raw_hdrs or ()) if str(k).strip()]
    return {
        "url": str(getattr(link, "url", "") or ""),
        "upstream_headers": tuple(hdr_pairs),
        "headers": {k: v for k, v in hdr_pairs},
        "account_id": int(getattr(link, "account_id", 0) or 0),
        "drive_key": dkey,
        "resolved_drive_key": str(getattr(link, "resolved_drive_key", "") or dkey).strip().lower(),
        "file_size": int(getattr(link, "size", 0) or 0),
        "cache_state": str(cache_state or ""),
        "resolve_ms": float(resolve_ms or 0.0),
        "hop_ms": float(hop_ms or 0.0),
    }


def webdav_list_top_dirs(db: Session | None = None) -> list[str]:
    """列出内置 WebDAV 媒体库顶层目录（external 异常/absent 均安全降级返回 []，绝不阻断配置页）。"""
    mode = get_core_mode()
    if mode == "absent":
        return []
    if mode == "external":
        try:
            resp = _core_request("GET", "/internal/v1/webdav/top-dirs", timeout=(0.8, 2.0))
            if resp.status_code == 200 and resp.content:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("roots"), list):
                    return [str(x) for x in data["roots"] if str(x or "").strip()]
        except Exception as exc:
            logger.debug("core_client webdav_list_top_dirs degraded to empty: %s", exc)
        return []

    from app.services.uds_control_service import list_webdav_top_dirs

    return list(list_webdav_top_dirs(db) or [])


def webdav_self_test(db: Session | None = None) -> dict[str, Any]:
    """执行内置 WebDAV 一键自检（external 走 /internal/v1/webdav/self-test，inprocess 本地执行，absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("内置 WebDAV 自检")
    if mode == "external":
        try:
            resp = _core_request("POST", "/internal/v1/webdav/self-test", timeout=(1.0, 20.0))
        except Exception as exc:
            raise ApiError(
                code="CORE_ENGINE_UNAVAILABLE",
                message=f"内置 WebDAV 自检失败：无法连接核心边车服务（{str(exc)[:100]}）",
                http_status=503,
            ) from exc
        if resp.status_code != 200:
            raise ApiError(
                code="CORE_ENGINE_UNAVAILABLE",
                message=f"内置 WebDAV 自检失败（核心边车返回 HTTP {resp.status_code}）",
                http_status=503 if resp.status_code >= 500 else resp.status_code,
            )
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {"ok": False}

    from app.services.uds_control_service import run_dataplane_webdav_selfcheck

    return run_dataplane_webdav_selfcheck(db)


def get_reverse_proxy_status(*, timeout: float = 2.0) -> dict[str, Any]:
    """查询反代 302 插件运行状态（external 走 /internal/v1/reverse-proxy/status，inprocess 本地，absent 返回 state='absent'）。"""
    mode = get_core_mode()
    if mode == "absent":
        return {"enabled": False, "running": False, "listeners": [], "state": "absent"}
    if mode == "external":
        try:
            resp = _core_request(
                "GET",
                "/internal/v1/reverse-proxy/status",
                timeout=(min(1.0, float(timeout)), float(timeout)),
            )
            if resp.status_code == 200 and resp.content:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            return {
                "enabled": False,
                "running": False,
                "listeners": [],
                "state": "unreachable",
                "last_error": f"HTTP {resp.status_code}",
            }
        except Exception as exc:
            return {
                "enabled": False,
                "running": False,
                "listeners": [],
                "state": "unreachable",
                "last_error": str(exc)[:140],
            }

    from app.services.snapshot_proxy import _is_reverse_proxy_env_disabled
    from app.services.uds_control_service import fetch_dataplane_metrics

    env_mode = "0" if _is_reverse_proxy_env_disabled() else (str(os.getenv("REVERSE_PROXY_302_ENABLED") or "auto").strip() or "auto")
    dp = fetch_dataplane_metrics(timeout=timeout)
    rp = dp.get("reverse_proxy")
    if isinstance(rp, dict):
        return {**rp, "env_mode": env_mode}
    return {"enabled": False, "running": False, "listeners": [], "engine": "go-dataplane", "env_mode": env_mode}


def reload_reverse_proxy(*, timeout: float = 15.0) -> dict[str, Any]:
    """热重载反代 302 监听器（external 走 /internal/v1/reverse-proxy/reload，inprocess 本地，absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("反代 302 监听重载")
    if mode == "external":
        try:
            resp = _core_request(
                "POST",
                "/internal/v1/reverse-proxy/reload",
                timeout=(0.8, float(timeout)),
            )
        except Exception as exc:
            raise ApiError(
                code="CORE_ENGINE_UNAVAILABLE",
                message=f"反代 302 重载失败：无法连接核心边车服务（{str(exc)[:100]}）",
                http_status=503,
            ) from exc
        if resp.status_code != 200:
            raise ApiError(
                code="CORE_ENGINE_UNAVAILABLE",
                message=f"反代 302 重载失败（核心边车返回 HTTP {resp.status_code}）",
                http_status=503 if resp.status_code >= 500 else resp.status_code,
            )
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {"ok": True}

    from app.services.uds_control_service import push_dataplane_snapshot

    push_dataplane_snapshot()
    return get_reverse_proxy_status(timeout=min(2.0, float(timeout)))


def routing_rpc(method, path, **params):
    return _core_json_call(method, "/internal/v1/routing/" + path, feature="分流工作台",
                           params=params, timeout=(0.8, 3 if method == "GET" else 60))


def read_admission_authority(*, reconcile_sync: bool = False):
    if get_core_mode() == "external":
        try:
            result = routing_rpc("GET", "admission", reconcile_sync=reconcile_sync)
            return result.get("live") or {}, result.get("status") or {}
        except ApiError as exc:
            logger.warning("External admission unavailable status=%s", exc.http_status)
            return {}, {}
    if get_core_mode() != "inprocess":
        return {}, {}
    from app.services.uds_control_service import call_dataplane_admin
    live = call_dataplane_admin("GET", "/go-admin/v1/admission/accounts", timeout=1.5)
    status = call_dataplane_admin("GET", "/go-admin/v1/status", timeout=1.5) if reconcile_sync else None
    return live or {}, status or {}


def clear_dataplane_account(account_id: int) -> dict[str, Any]:
    if get_core_mode() == "external":
        return routing_rpc("POST", f"accounts/{int(account_id)}/release-leases")
    require_inprocess("清理准入账本")
    from app.services.uds_control_service import clear_dataplane_account as clear
    return clear(account_id)


def materialize_replica_job(**kwargs):
    require_inprocess()
    from app.services.playback_replica.materialize import ensure_sub_replica
    return ensure_sub_replica(**kwargs)

def materialize_replica_batch_115(**kwargs):
    require_inprocess()
    from app.services.playback_replica.materialize import ensure_115_sub_replicas_batch
    return ensure_115_sub_replicas_batch(**kwargs)

def request_dataplane_write_permit(account_id: int, drive_type: str, *, purpose: str = "seeding", session_bind=None) -> tuple[bool, str]:
    require_inprocess("写入许可")
    from app.services.uds_control_service import request_dataplane_write_permit as _req
    return _req(account_id, drive_type, purpose=purpose, session_bind=session_bind)


def invalidate_local_routing_policy_cache() -> None:
    """M2: 纯内存零 DB 失效本进程路由策略缓存（仅 inprocess 态执行）。"""
    if get_core_mode() != "inprocess": return
    try:
        from app.services import dl2_redirect
        dl2_redirect.invalidate_dl2_routing_policy_cache()
    except Exception as exc:
        logger.debug("core_client invalidate_local_routing_policy_cache skipped: %s", exc)

def update_local_accel_config_cache(cfg: dict[str, Any]) -> None:
    _ = cfg
    if get_core_mode() != "inprocess": return
    try:
        from app.services.uds_control_service import push_dataplane_snapshot
        push_dataplane_snapshot()
    except Exception as exc:
        logger.debug("core_client update_local_accel_config_cache skipped: %s", exc)

def evict_drive_playback_cache(drive_type: str, *, push_snapshot: bool = True) -> dict[str, Any]:
    """按 drive_type 驱逐 Python dl2 / Go 数据面 LinkCache 并可选推送最新 RuntimeSnapshot。"""
    mode = get_core_mode()
    if mode == "absent": return {"ok": False, "skipped": True, "mode": "absent"}
    if mode == "external":
        res = notify_core_sync(clear_dl2_cache=True, drive_type=drive_type, invalidate_accounts=True, return_detail=True)
        return res if isinstance(res, dict) else {"ok": bool(res), "mode": "external"}
    try:
        from app.services import dl2_redirect
        from app.services.uds_control_service import evict_dataplane_cache, push_dataplane_snapshot
        dl2_redirect.dl2_link_cache.clear()
        evict_dataplane_cache(drive=drive_type)
        if push_snapshot: push_dataplane_snapshot()
        return {"ok": True, "mode": "inprocess", "drive": drive_type}
    except Exception as exc:
        logger.debug("core_client evict_drive_playback_cache(%s) skipped: %s", drive_type, exc)
        return {"ok": False, "mode": "inprocess", "error": str(exc)}

def evict_account_playback_cache(account_id: int, *, db: Any = None, push_snapshot: bool = True) -> dict[str, Any]:
    """按 account_id 显式驱逐 Python dl2 直链/负缓存与 Go LinkCache（供解冻租约与账号变更后立即失效）。"""
    aid, mode = int(account_id or 0), get_core_mode()
    if aid <= 0 or mode == "absent": return {"ok": False, "skipped": True, "mode": mode}
    if mode == "external":
        res = notify_core_sync(clear_dl2_cache=True, account_id=aid, invalidate_accounts=True, return_detail=True)
        return res if isinstance(res, dict) else {"ok": bool(res), "mode": "external"}
    try:
        from app.services import dl2_redirect
        from app.services.uds_control_service import evict_dataplane_cache, push_dataplane_snapshot
        dl2_redirect.dl2_link_cache.evict_account(aid)
        dl2_redirect.invalidate_dl2_routing_policy_cache()
        evict_dataplane_cache(account_id=aid)
        if push_snapshot: push_dataplane_snapshot(db=db)
        return {"ok": True, "mode": "inprocess", "account_id": aid}
    except Exception as exc:
        logger.debug("core_client evict_account_playback_cache(%s) skipped: %s", aid, exc)
        return {"ok": False, "mode": "inprocess", "error": str(exc)}

def push_runtime_snapshot_best_effort(*, db: Any = None) -> dict[str, Any] | None:
    invalidate_runtime_generation()
    if (mode := get_core_mode()) == "external":
        from app.services.backup_restore_parts import generational_state as state
        try:
            pending = None if state.is_external_writes_enabled() else state.get_restore_generation_state()
        except OSError as exc:
            logger.warning("Cannot check pending restore (%s)", type(exc).__name__)
            pending = None
        ack = notify_core_sync(clear_dl2_cache=True, invalidate_accounts=True, return_detail=True)
        if pending:
            from app.services.backup_restore_parts.full_restore_runner import reverify_full_restore_readiness
            reverify_full_restore_readiness(pending, ack)
        return ack
    if mode != "inprocess":
        return None
    try:
        from app.services.uds_control_service import push_dataplane_snapshot
        return push_dataplane_snapshot(db=db)
    except Exception as exc:
        logger.debug("core_client push_runtime_snapshot_best_effort skipped: %s", exc)
        return None

def clear_local_stream_ram_cache() -> int:
    if get_core_mode() != "inprocess":
        return 0
    try:
        from app.services.uds_control_service import clear_dataplane_head_cache
        return int(clear_dataplane_head_cache().get("ram_cleared") or 0)
    except Exception as exc:
        logger.debug("core_client clear_local_stream_ram_cache skipped: %s", exc)
        return 0

def clear_local_head_disk_cache() -> dict[str, Any]:
    if get_core_mode() != "inprocess":
        return {"removed_files": 0, "freed_bytes": 0}
    from app.services.uds_control_service import clear_local_head_cache_dir
    return dict(clear_local_head_cache_dir() or {})

def clear_stream_cache() -> dict[str, Any]:
    """清理播放片头与内存范围缓存（external 走 sync，inprocess 清本地，absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("播放片头缓存清理")
    if mode == "external":
        res = notify_core_sync(clear_head_cache=True, return_detail=True)
        if isinstance(res, dict) and res.get("ok") and isinstance(res.get("head_cache_cleared"), dict):
            hc = dict(res["head_cache_cleared"])
            return {"ok": True, "removed_files": int(hc.get("removed_files") or 0), "freed_bytes": int(hc.get("freed_bytes") or 0), "ram_cleared": int(hc.get("ram_cleared") or 0), "scope": "playback_process"}
        raw_err = str(res.get("error") or "playback_process_unreachable") if isinstance(res, dict) else "playback_process_unreachable"
        raise ApiError(code="CORE_ENGINE_UNAVAILABLE", message=f"播放片头缓存清理失败：{raw_err[:120]}", http_status=503)
    from app.services.uds_control_service import clear_dataplane_head_cache
    # 离线回退由控制面统一处理，Go 返回零删除也已完成清理。
    return clear_dataplane_head_cache()


def _cas_engine_fallback_stats(*, state: str, error: str) -> dict[str, Any]:
    return {
        "backend": "absent" if state == "absent" else "dl302",
        "native_enabled": False,
        "state": state,
        "error": error,
        "supported_source_drives": [],
        "supported_rapid_drives": [],
        "hash_algorithms": [],
        "hash_cache_entries": 0,
        "local_cas_files": 0,
        "total_tasks": 0,
        "active_tasks": 0,
    }


def get_cas_engine_stats(*, timeout: float = 2.0) -> dict[str, Any]:
    """查询原生 CAS 引擎运行态统计（external 走 /internal/v1/cas/stats，inprocess 本地，absent 返回降级字典）。"""
    mode = get_core_mode()
    if mode == "absent":
        return _cas_engine_fallback_stats(state="absent", error="CORE_ENGINE_UNAVAILABLE")
    if mode == "external":
        try:
            resp = _core_request(
                "GET",
                "/internal/v1/cas/stats",
                timeout=(min(0.8, float(timeout)), float(timeout)),
            )
            if resp.status_code == 200 and resp.content:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            return _cas_engine_fallback_stats(state="unreachable", error=f"HTTP {resp.status_code}")
        except Exception as exc:
            return _cas_engine_fallback_stats(state="unreachable", error=str(exc)[:140])

    from app.services import native_cas

    return native_cas.get_native_cas_engine_stats()


def is_native_cas_enabled_runtime() -> bool:
    """判断运行时原生 CAS 引擎是否开启（inprocess 透传 native_cas.is_native_cas_enabled 兼容旧单测）。"""
    mode = get_core_mode()
    if mode == "absent":
        return False
    if mode == "external":
        return bool(get_cas_engine_stats().get("native_enabled"))
    from app.services import native_cas

    return bool(native_cas.is_native_cas_enabled())


def has_playable_cas_manifest(rel_path: str, *, cas_root_dir: str = "") -> bool:
    """判断相对路径是否存在可播本地 CAS 清单（absent 或外部不可达安全返回 False，绝不阻断 STRM 生成）。"""
    mode = get_core_mode()
    if mode == "absent":
        return False
    if mode == "external":
        try:
            resp = _core_request(
                "POST",
                "/internal/v1/cas/manifest/exists",
                json_body={"rel_path": str(rel_path or ""), "cas_root_dir": str(cas_root_dir or "")},
                timeout=(0.6, 2.0),
            )
            if resp.status_code == 200 and resp.content:
                data = resp.json()
                if isinstance(data, dict):
                    return bool(data.get("exists"))
        except Exception as exc:
            logger.debug("core_client has_playable_cas_manifest degraded to False: %s", exc)
        return False

    from app.services import native_cas

    return bool(native_cas.has_playable_local_cas_manifest(rel_path, cas_root_dir=cas_root_dir))


def has_playable_cas_manifests_batch(
    rel_paths: Iterable[str],
    *,
    cas_root_dir: str = "",
    batch_size: int = 500,
) -> dict[str, bool]:
    """批量判断相对路径列表是否存在可播本地 CAS 清单（external 自动按 <=500 分片，absent 降级全 False）。"""
    unique_paths: list[str] = []
    seen: set[str] = set()
    for raw in rel_paths or ():
        key = str(raw or "")
        if not key or key in seen:
            continue
        seen.add(key)
        unique_paths.append(key)
    if not unique_paths:
        return {}

    mode = get_core_mode()
    if mode == "absent":
        return {p: False for p in unique_paths}
    if mode == "external":
        eff_batch = max(1, min(500, int(batch_size or 500)))
        eff_root = str(cas_root_dir or "")
        out: dict[str, bool] = {}
        for i in range(0, len(unique_paths), eff_batch):
            chunk = unique_paths[i : i + eff_batch]
            chunk_map = {p: False for p in chunk}
            try:
                resp = _core_request(
                    "POST",
                    "/internal/v1/cas/manifests/exists-batch",
                    json_body={"rel_paths": chunk, "cas_root_dir": eff_root},
                    timeout=(0.8, 5.0),
                )
                if resp.status_code == 200 and resp.content:
                    data = resp.json()
                    raw_exists = data.get("exists") if isinstance(data, dict) else None
                    if isinstance(raw_exists, dict):
                        for p in chunk:
                            chunk_map[p] = bool(raw_exists.get(p))
            except Exception as exc:
                logger.debug("core_client has_playable_cas_manifests_batch degraded to False: %s", exc)
            out.update(chunk_map)
        return out

    from app.services import native_cas

    raw_res = native_cas.has_playable_local_cas_manifests_batch(unique_paths, cas_root_dir=cas_root_dir)
    return {p: bool((raw_res or {}).get(p)) for p in unique_paths}


def lookup_cas_cached_hashes(
    account_id: int,
    file_path: str,
    file_id: str,
    size: int,
    *,
    expected_md5: str = "",
    expected_pre_md5: str = "",
) -> Any | None:
    """查询严格哈希缓存（external 返回属性兼容 SimpleNamespace，inprocess 返回原生 FileHashes，absent 返回 None）。"""
    mode = get_core_mode()
    if mode == "absent":
        return None
    if mode == "external":
        try:
            resp = _core_request(
                "POST",
                "/internal/v1/cas/hashes/lookup",
                json_body={
                    "account_id": int(account_id or 0),
                    "file_path": str(file_path or ""),
                    "file_id": str(file_id or ""),
                    "size": int(size or 0),
                    "expected_md5": str(expected_md5 or ""),
                    "expected_pre_md5": str(expected_pre_md5 or ""),
                },
                timeout=(0.6, 2.0),
            )
            if resp.status_code == 200 and resp.content:
                data = resp.json()
                if isinstance(data, dict) and data.get("found") and isinstance(data.get("hashes"), dict):
                    h = data["hashes"]
                    return SimpleNamespace(
                        size=int(h.get("size") or 0),
                        md5=str(h.get("md5") or ""),
                        sha1=str(h.get("sha1") or ""),
                        sha256=str(h.get("sha256") or ""),
                        pre_sha1=str(h.get("pre_sha1") or ""),
                        pre_md5=str(h.get("pre_md5") or ""),
                        slice_md5=str(h.get("slice_md5") or ""),
                    )
        except Exception as exc:
            logger.debug("core_client lookup_cas_cached_hashes degraded to None: %s", exc)
        return None

    from app.services import native_cas

    return native_cas.lookup_cached_hashes(
        int(account_id),
        str(file_path or ""),
        str(file_id or ""),
        int(size or 0),
        expected_md5=str(expected_md5 or ""),
        expected_pre_md5=str(expected_pre_md5 or ""),
    )


def submit_cas_task(
    db: Session | None = None,
    *,
    account: Any = None,
    account_id: int | None = None,
    base_paths: list[str],
    cas_root_dir: str,
    fast_compute: bool = False,
    fast_compute_only: bool = False,
    target_account_ids: list[int] | None = None,
    dir_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
    run_async: bool = True,
) -> dict[str, Any]:
    """提交原生 CAS 离线生成任务（absent 抛 503 CORE_ENGINE_UNAVAILABLE）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")

    eff_account_id = int(account_id if account_id is not None else getattr(account, "id", 0))
    if mode == "external":
        return _core_json_call(
            "POST",
            "/internal/v1/cas/tasks/submit",
            feature="提交原生 CAS 任务",
            json_body={
                "account_id": eff_account_id,
                "base_paths": list(base_paths or []),
                "cas_root_dir": str(cas_root_dir or ""),
                "fast_compute": bool(fast_compute),
                "fast_compute_only": bool(fast_compute_only),
                "target_account_ids": list(target_account_ids) if target_account_ids is not None else None,
                "dir_paths": list(dir_paths) if dir_paths is not None else None,
                "file_paths": list(file_paths) if file_paths is not None else None,
                "run_async": bool(run_async),
            },
            timeout=(0.8, 10.0 if run_async else 60.0),
        )

    from app.core.errors import not_found
    from app.db.session import session_scope
    from app.models.drive_account import DriveAccount
    from app.services import native_cas

    def _run(sess: Session) -> dict[str, Any]:
        acc_obj = account if account is not None else sess.get(DriveAccount, eff_account_id)
        if acc_obj is None:
            raise not_found("DL302_CAS_ACCOUNT_NOT_FOUND", "指定的网盘账号不存在")
        return native_cas.submit_native_cas_task(
            sess,
            account=acc_obj,
            base_paths=list(base_paths or []),
            cas_root_dir=str(cas_root_dir or ""),
            fast_compute=bool(fast_compute),
            fast_compute_only=bool(fast_compute_only),
            target_account_ids=list(target_account_ids) if target_account_ids is not None else None,
            dir_paths=list(dir_paths) if dir_paths is not None else None,
            file_paths=list(file_paths) if file_paths is not None else None,
            run_async=bool(run_async),
        )

    if db is not None:
        return _run(db)
    with session_scope(auto_commit=False) as short_db:
        return _run(short_db)


def list_cas_tasks(
    *,
    drive_type: str = "",
    account: str = "",
    limit: int = 5,
    latest_per_account: bool = False,
    include_detail: bool | None = None,
    db: Any = None,
) -> list[dict[str, Any]]:
    """列举原生 CAS 任务（absent 态安全返回 []，避免驱动概览页 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        return []
    if mode == "external":
        params: dict[str, Any] = {
            "drive_type": str(drive_type or ""),
            "account": str(account or ""),
            "limit": max(1, int(limit or 5)),
        }
        if latest_per_account:
            params["latest_per_account"] = "true"
        data = _core_json_call(
            "GET",
            "/internal/v1/cas/tasks",
            feature="查询原生 CAS 任务列表",
            params=params,
            timeout=(0.8, 5.0),
        )
        items = data.get("items")
        return list(items) if isinstance(items, list) else []

    from app.services import native_cas

    return list(
        native_cas.list_native_cas_tasks(
            drive_type=drive_type,
            account=account,
            limit=limit,
            latest_per_account=bool(latest_per_account),
            include_detail=include_detail,
            db=db,
        )
        or []
    )


def get_cas_task(task_id: str) -> dict[str, Any]:
    """查询单个原生 CAS 任务详情（absent 抛 503，external 精确透传 404）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call(
            "GET",
            f"/internal/v1/cas/tasks/{quote(str(task_id or ''), safe='')}",
            feature="查询原生 CAS 任务",
            timeout=(0.8, 5.0),
        )
    from app.services import native_cas

    return native_cas.get_native_cas_task(task_id)


def list_cas_task_items(task_id: str) -> list[dict[str, Any]]:
    """查询原生 CAS 任务明细条目（absent 抛 503，external 精确透传 404）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        data = _core_json_call(
            "GET",
            f"/internal/v1/cas/tasks/{quote(str(task_id or ''), safe='')}/items",
            feature="查询原生 CAS 任务明细",
            timeout=(0.8, 5.0),
        )
        items = data.get("items")
        return list(items) if isinstance(items, list) else []
    from app.services import native_cas

    return list(native_cas.list_native_cas_task_items(task_id) or [])


def pause_cas_task(task_id: str) -> dict[str, Any]:
    """暂停原生 CAS 任务（absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call(
            "POST",
            f"/internal/v1/cas/tasks/{quote(str(task_id or ''), safe='')}/pause",
            feature="暂停原生 CAS 任务",
            timeout=(0.8, 5.0),
        )
    from app.services import native_cas

    return native_cas.pause_native_cas_task(task_id)


def resume_cas_task(task_id: str) -> dict[str, Any]:
    """恢复原生 CAS 任务（absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call(
            "POST",
            f"/internal/v1/cas/tasks/{quote(str(task_id or ''), safe='')}/resume",
            feature="恢复原生 CAS 任务",
            timeout=(0.8, 5.0),
        )
    from app.services import native_cas

    return native_cas.resume_native_cas_task(task_id)


def cancel_cas_task(task_id: str) -> dict[str, Any]:
    """取消原生 CAS 任务（absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call(
            "POST",
            f"/internal/v1/cas/tasks/{quote(str(task_id or ''), safe='')}/cancel",
            feature="取消原生 CAS 任务",
            timeout=(0.8, 5.0),
        )
    from app.services import native_cas

    return native_cas.cancel_native_cas_task(task_id)


def delete_cas_task(task_id: str) -> dict[str, Any]:
    """删除单条终态原生 CAS 任务及其明细（absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call(
            "DELETE",
            f"/internal/v1/cas/tasks/{quote(str(task_id or ''), safe='')}",
            feature="删除原生 CAS 任务",
            timeout=(0.8, 10.0),
        )
    from app.services import native_cas

    return native_cas.delete_native_cas_task(task_id)


def purge_cas_tasks(
    *,
    drive_type: str | None = None,
    account: str | None = None,
    account_id: int | None = None,
    statuses: list[str] | None = None,
) -> dict[str, Any]:
    """批量清理终态原生 CAS 任务（absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call(
            "POST",
            "/internal/v1/cas/tasks/purge",
            feature="清理原生 CAS 任务",
            json_body={
                "account_id": int(account_id) if account_id is not None else None,
                "drive_type": str(drive_type or "").strip() or None,
                "account": str(account or "").strip() or None,
                "statuses": list(statuses) if statuses is not None else None,
            },
            timeout=(0.8, 15.0),
        )

    eff_drive = str(drive_type or "").strip() or None
    eff_account = str(account or "").strip() or None
    if account_id is not None and not eff_drive and not eff_account:
        from app.core.errors import not_found
        from app.db.session import session_scope
        from app.models.drive_account import DriveAccount

        with session_scope(auto_commit=False) as short_db:
            acc = short_db.get(DriveAccount, int(account_id))
            if acc is None:
                raise not_found("DL302_CAS_ACCOUNT_NOT_FOUND", "网盘账号不存在")
            eff_drive = str(acc.drive_type or "").strip() or None
            eff_account = str(acc.name or "").strip() or None

    from app.services import native_cas

    return native_cas.purge_native_cas_tasks(
        drive_type=eff_drive,
        account=eff_account,
        statuses=statuses,
    )


def dry_run_cas_rapid_probe(
    db: Session | None = None,
    *,
    account: Any = None,
    account_id: int | None = None,
    file_path: str,
    target_account_ids: list[int] | None = None,
    allow_stream_hash: bool = False,
    hashes_override: dict[str, str] | None = None,
    file_size_override: int | None = None,
) -> dict[str, Any]:
    """跨盘秒传兼容性干跑探测（absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")

    eff_account_id = int(account_id if account_id is not None else getattr(account, "id", 0))
    if mode == "external":
        return _core_json_call(
            "POST",
            "/internal/v1/cas/rapid-dry-run",
            feature="CAS 跨盘秒传探测",
            json_body={
                "account_id": eff_account_id,
                "file_path": str(file_path or ""),
                "target_account_ids": list(target_account_ids) if target_account_ids is not None else None,
                "allow_stream_hash": bool(allow_stream_hash),
                "hashes_override": dict(hashes_override) if hashes_override is not None else None,
                "file_size_override": file_size_override,
            },
            timeout=(0.8, 30.0),
        )

    from app.core.errors import not_found
    from app.db.session import session_scope
    from app.models.drive_account import DriveAccount
    from app.services import native_cas

    def _run(sess: Session) -> dict[str, Any]:
        acc_obj = account if account is not None else sess.get(DriveAccount, eff_account_id)
        if acc_obj is None:
            raise not_found("DL302_CAS_ACCOUNT_NOT_FOUND", "指定的网盘账号不存在")
        return native_cas.dry_run_native_cas_rapid_probe(
            sess,
            account=acc_obj,
            file_path=file_path,
            target_account_ids=list(target_account_ids) if target_account_ids is not None else None,
            allow_stream_hash=bool(allow_stream_hash),
            hashes_override=dict(hashes_override) if hashes_override is not None else None,
            file_size_override=file_size_override,
        )

    if db is not None:
        return _run(db)
    with session_scope(auto_commit=False) as short_db:
        return _run(short_db)


def list_cas_assets(
    db: Session | None = None,
    *,
    filter_mode: str = "all",
    q: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    """列举本地 CAS 清单资产（absent 抛 503）。"""
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call(
            "GET",
            "/internal/v1/cas/assets",
            feature="查询原生 CAS 资产",
            params={
                "filter_mode": str(filter_mode or "all"),
                "q": str(q or ""),
                "limit": max(1, int(limit or 100)),
            },
            timeout=(0.8, 10.0),
        )

    from app.db.session import session_scope
    from app.services import native_cas

    if db is not None:
        return native_cas.list_native_cas_assets(db, filter_mode=filter_mode, q=q, limit=limit)
    with session_scope(auto_commit=False) as short_db:
        return native_cas.list_native_cas_assets(short_db, filter_mode=filter_mode, q=q, limit=limit)


def cleanup_orphan_cas_manifests(db: Session | None = None, *, dry_run: bool = True, include_remote_replicas: bool = False) -> dict[str, Any]:
    return _call_cas_asset_write(db, "/internal/v1/cas/assets/cleanup", "清理孤儿 CAS 清单", {"dry_run": bool(dry_run), "include_remote_replicas": bool(include_remote_replicas)}, "cleanup_orphan_cas_manifests")

def delete_cas_asset(db: Session | None = None, *, store_rel_path: str, delete_remote_replicas: bool = False, dry_run: bool = True) -> dict[str, Any]:
    return _call_cas_asset_write(db, "/internal/v1/cas/assets/delete", "删除单条 CAS 资产", {"store_rel_path": str(store_rel_path or ""), "delete_remote_replicas": bool(delete_remote_replicas), "dry_run": bool(dry_run)}, "delete_single_cas_asset")

def batch_delete_cas_assets(db: Session | None = None, *, store_rel_paths: list[str], delete_remote_replicas: bool = False, dry_run: bool = True) -> dict[str, Any]:
    return _call_cas_asset_write(db, "/internal/v1/cas/assets/batch-delete", "批量删除 CAS 资产", {"store_rel_paths": list(store_rel_paths or []), "delete_remote_replicas": bool(delete_remote_replicas), "dry_run": bool(dry_run)}, "batch_delete_cas_assets")

def remove_cas_backup_account(db: Session | None = None, *, account_id: int, delete_remote_replicas: bool = False, dry_run: bool = True) -> dict[str, Any]:
    return _call_cas_asset_write(db, "/internal/v1/cas/assets/remove-account", "按备盘移除 CAS 副本", {"account_id": int(account_id), "delete_remote_replicas": bool(delete_remote_replicas), "dry_run": bool(dry_run)}, "remove_cas_backup_account_replicas")


def _call_cas_asset_write(db: Session | None, path: str, feature: str, payload: dict[str, Any], fn_name: str) -> dict[str, Any]:
    mode = get_core_mode()
    if mode == "absent":
        raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call("POST", path, feature=feature, json_body=payload, timeout=(0.8, 30.0))
    from app.services import native_cas

    return getattr(native_cas, fn_name)(db, **payload)


def run_after_commit(db: Session | None, callback: Callable[[], Any]) -> None:
    """在当前 SQLAlchemy Session 顶层事务提交后执行回调（防止持 SQLite 写锁跨连接/跨进程死锁）。"""
    from app.services.transaction_hooks import defer_until_commit

    defer_until_commit(db, callback)


def _strip_base_prefix(full_path: str, base_paths: list[str]) -> str | None:
    """最长前缀优先剥离挂载根，防止 `/` 或短父路径提前抢先命中。"""
    norm_full = "/" + str(full_path or "").strip().replace("\\", "/").strip("/")
    ordered_bases = sorted(
        {
            "/" + str(bp or "").strip().replace("\\", "/").strip("/")
            for bp in (base_paths or [])
            if str(bp or "").strip()
        },
        key=lambda x: (0 if x == "/" else len(x)),
        reverse=True,
    )
    for norm_bp in ordered_bases:
        if norm_bp == "/":
            return norm_full.lstrip("/")
        if norm_full == norm_bp:
            return ""
        if norm_full.startswith(norm_bp + "/"):
            return norm_full[len(norm_bp) + 1 :]
    return None


def mark_media_replicas_orphaned(db: Session, *, account_id: int, rel_paths: Iterable[str],
                                 source_fid: str = "", source_version: str = "") -> int:
    """Shell 本地短事务辅助：按 <=100 路径分块将受删除/改名/4K洗版影响的 media_replicas 标记为 orphaned。"""
    aid = int(account_id or 0)
    if not source_fid or not source_version:
        return 0
    if aid <= 0 or importlib.util.find_spec("app.models.media_replica") is None:
        return 0

    from datetime import datetime, timezone
    import hashlib
    from sqlalchemy import or_, update
    from app.models.drive_account import DriveAccount
    from app.models.media_replica import MediaReplica, compute_origin_path_hash, normalize_replica_rel_path
    from app.services.dl302_settings import (
        extract_dl302_cache_base_paths,
        extract_dl302_cas_base_paths,
        extract_dl302_strm_scan_base_paths,
    )

    base_paths: list[str] = []
    try:
        acc = db.get(DriveAccount, aid)
        if acc is not None:
            for getter in (extract_dl302_cas_base_paths, extract_dl302_strm_scan_base_paths, extract_dl302_cache_base_paths):
                try:
                    for bp in getter(acc) or []:
                        nb = "/" + str(bp or "").strip().replace("\\", "/").strip("/")
                        if nb and nb not in base_paths:
                            base_paths.append(nb)
                except Exception as exc:
                    logger.debug("mark_media_replicas_orphaned extract base paths skipped acc=%s err=%s", aid, exc)
    except Exception as exc:
        logger.debug("mark_media_replicas_orphaned load account skipped acc=%s err=%s", aid, exc)

    ordered_cands: list[str] = []
    seen_norms: set[str] = set()
    for raw in rel_paths or ():
        norm_rel = normalize_replica_rel_path(str(raw or ""))
        if not norm_rel:
            continue
        full_p = "/" + norm_rel
        cands = [norm_rel]
        if base_paths:
            stripped_rel = _strip_base_prefix(full_p, base_paths)
            if stripped_rel:
                norm_stripped = normalize_replica_rel_path(stripped_rel)
                if norm_stripped and norm_stripped not in cands:
                    cands.append(norm_stripped)
        for cand in cands:
            if cand not in seen_norms:
                seen_norms.add(cand)
                ordered_cands.append(cand)

    if not ordered_cands:
        return 0

    total_updated = 0
    now_utc = datetime.now(timezone.utc)
    try:
        for chunk_start in range(0, len(ordered_cands), 100):
            chunk = ordered_cands[chunk_start : chunk_start + 100]
            path_variants: set[str] = set()
            hash_variants: set[str] = set()
            prefix_clauses: list[Any] = []
            for cand in chunk:
                hash_variants.add(compute_origin_path_hash(cand))
                for variant in (cand, "/" + cand):
                    path_variants.add(variant)
                    hash_variants.add(hashlib.sha256(variant.encode("utf-8")).hexdigest())
                    esc = _escape_like_pattern(variant)
                    prefix_clauses.append(MediaReplica.origin_rel_path.like(f"{esc}/%", escape="\\"))
            conds: list[Any] = []
            if hash_variants:
                conds.append(MediaReplica.origin_path_hash.in_(sorted(hash_variants)))
            if path_variants:
                conds.append(MediaReplica.origin_rel_path.in_(sorted(path_variants)))
            conds.extend(prefix_clauses)
            if not conds:
                continue
            res = db.execute(
                update(MediaReplica)
                .where(
                    MediaReplica.origin_account_id == aid,
                    MediaReplica.state.in_(("active", "stale")),
                    MediaReplica.source_fid == source_fid,
                    MediaReplica.source_version == source_version,
                    or_(*conds),
                )
                .values(state="orphaned", updated_at=now_utc)
            )
            total_updated += max(0, int(getattr(res, "rowcount", 0) or 0))
        return total_updated
    except Exception as exc:
        logger.warning("mark_media_replicas_orphaned failed account_id=%s err=%s", aid, exc)
        return total_updated


def notify_cas_source_lifecycle_change(
    *,
    event: str,
    account_id: int,
    rel_paths: list[str],
    new_rel_path: str | None = None,
) -> dict[str, Any]:
    """Best-effort 通知 Core 源视频删改/洗版失效 CAS 哈希缓存、.cas 清单与 dl2 缓存。"""
    paths = [str(p or "").strip() for p in (rel_paths or []) if str(p or "").strip()]
    if not paths:
        return {"ok": True, "skipped": True, "reason": "empty_paths"}

    mode = get_core_mode()
    if mode == "absent":
        return {"ok": False, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE"}

    eff_event = str(event or "delete").strip() or "delete"
    eff_aid = int(account_id or 0)
    eff_new = str(new_rel_path or "").strip() or None

    if mode == "external":
        try:
            resp = _core_request("POST", "/internal/v1/cas/lifecycle/source-changed", json_body={"event": eff_event, "account_id": eff_aid, "rel_paths": paths, "new_rel_path": eff_new}, timeout=(0.6, 5.0))
            if 200 <= resp.status_code < 300:
                data = resp.json() if resp.content else {}
                return {**(data if isinstance(data, dict) else {}), "ok": True, "mode": "external"}
            logger.warning("core_client notify_cas_source_lifecycle_change non-2xx status=%s event=%s account_id=%s", resp.status_code, eff_event, eff_aid)
            return {"ok": False, "mode": "external", "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            logger.warning("core_client notify_cas_source_lifecycle_change failed event=%s account_id=%s err=%s", eff_event, eff_aid, exc)
            return {"ok": False, "mode": "external", "error": str(exc)[:140]}
    try:
        from app.services import native_cas
        res = native_cas.handle_source_lifecycle_change(event=eff_event, account_id=eff_aid, rel_paths=paths, new_rel_path=eff_new)
        return {**(res if isinstance(res, dict) else {"result": res}), "ok": True, "mode": "inprocess"}
    except Exception as exc:
        logger.warning("core_client notify_cas_source_lifecycle_change inprocess failed event=%s account_id=%s err=%s", eff_event, eff_aid, exc)
        return {"ok": False, "mode": "inprocess", "error": str(exc)[:140]}


def notify_cas_account_deleted(account_id: int, *, account_name: str = "", drive_type: str = "") -> dict[str, Any]:
    """Best-effort 通知 Core 账号删除级联清理 CAS 缓存与孤儿台账/清单。"""
    eff_aid = int(account_id or 0)
    if eff_aid <= 0:
        return {"ok": True, "skipped": True, "reason": "invalid_account_id"}
    mode = get_core_mode()
    if mode == "absent":
        return {"ok": False, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE"}
    eff_name, eff_drive = str(account_name or "").strip(), str(drive_type or "").strip()
    if mode == "external":
        try:
            resp = _core_request("POST", "/internal/v1/cas/lifecycle/account-deleted", json_body={"account_id": eff_aid, "account_name": eff_name, "drive_type": eff_drive}, timeout=(0.6, 5.0))
            if 200 <= resp.status_code < 300:
                data = resp.json() if resp.content else {}
                return {**(data if isinstance(data, dict) else {}), "ok": True, "mode": "external"}
            logger.warning("core_client notify_cas_account_deleted non-2xx status=%s account_id=%s", resp.status_code, eff_aid)
            return {"ok": False, "mode": "external", "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            logger.warning("core_client notify_cas_account_deleted failed account_id=%s err=%s", eff_aid, exc)
            return {"ok": False, "mode": "external", "error": str(exc)[:140]}
    try:
        from app.services import native_cas
        res = native_cas.handle_account_deleted_cas_cleanup(account_id=eff_aid, account_name=eff_name, drive_type=eff_drive)
        return {**(res if isinstance(res, dict) else {"result": res}), "ok": True, "mode": "inprocess"}
    except Exception as exc:
        logger.warning("core_client notify_cas_account_deleted inprocess failed account_id=%s err=%s", eff_aid, exc)
        return {"ok": False, "mode": "inprocess", "error": str(exc)[:140]}


def reconcile_zombie_cas_tasks_on_startup() -> dict[str, Any]:
    """Wave 0 启动自愈：将重启遗留的 pending/running 僵尸 CAS 任务标为 failed。"""
    mode = get_core_mode()
    if mode == "absent": return {"ok": False, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE"}
    if mode == "external":
        try:
            resp = _core_request("POST", "/internal/v1/cas/tasks/reconcile-zombies", timeout=(0.4, 2.0))
            if 200 <= resp.status_code < 300:
                data = resp.json() if resp.content else {}
                return {**(data if isinstance(data, dict) else {}), "ok": True, "mode": "external"}
            return {"ok": False, "mode": "external", "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            logger.debug("core_client reconcile_zombie_cas_tasks_on_startup external skipped: %s", exc)
            return {"ok": False, "mode": "external", "error": str(exc)[:140]}
    try:
        from app.services import native_cas
        res = native_cas.reconcile_zombie_cas_tasks_on_startup()
        return {**res, "ok": bool(res.get("ok", True)), "mode": "inprocess"} if isinstance(res, dict) else {"ok": True, "reconciled": int(res or 0), "mode": "inprocess"}
    except Exception as exc:
        logger.warning("core_client reconcile_zombie_cas_tasks_on_startup inprocess failed: %s", exc)
        return {"ok": False, "mode": "inprocess", "error": str(exc)[:140]}

def migrate_legacy_casx_files(db: Session | None = None, *, dry_run: bool = True, limit: int = 50) -> dict[str, Any]:
    mode = get_core_mode()
    if mode == "absent": raise_core_unavailable("原生 CAS 引擎")
    if mode == "external":
        return _core_json_call("POST", "/internal/v1/cas/migrate-legacy", feature="迁移历史 CASX 文件", json_body={"dry_run": bool(dry_run), "limit": max(1, int(limit or 50))}, timeout=(0.8, 60.0))
    from app.services import native_cas
    return native_cas.migrate_legacy_casx_files(db, dry_run=bool(dry_run), limit=int(limit))

def schedule_edge_invalidation(*, event: str, drive_type: str = "", account_id: int = 0, paths: list[str] | None = None, clear_all: bool = False) -> None:
    if get_core_mode() != "inprocess": return
    from app.services.edge_gateway import schedule_edge_invalidation as _sched
    _sched(event=event, drive_type=drive_type, account_id=account_id, paths=paths or [], clear_all=clear_all)
def check_edge_nodes_offline_alerts_safe() -> dict[str, Any]:
    if get_core_mode() != "inprocess": return {"skipped": True, "checked_alerted": 0}
    from app.services.edge_gateway import check_edge_nodes_offline_alerts, has_edge_nodes_hint
    return {"skipped": True, "checked_alerted": 0} if has_edge_nodes_hint() is False else check_edge_nodes_offline_alerts()
def snapshot_edge_gateway_telemetry_safe(remote_edge: Any = None, *, merge_remote: bool = False) -> dict[str, Any]:
    if get_core_mode() != "inprocess":
        return dict(remote_edge) if isinstance(remote_edge, dict) and remote_edge else {"available": False, "state": get_core_mode()}
    from app.services.edge_gateway import merge_edge_gateway_telemetry, snapshot_edge_gateway_telemetry
    snap = snapshot_edge_gateway_telemetry()
    return merge_edge_gateway_telemetry(snap, remote_edge) if merge_remote else snap

def get_account_share_runtime_status(account_id: int) -> dict[str, Any]:
    if get_core_mode() != "inprocess": return {}
    from app.services.playback_replica import share_pool
    return share_pool.get_account_share_runtime_status(account_id)

def get_multi_account_topology_stats(db: Session | None = None) -> dict[str, Any]:
    if get_core_mode() == "external":
        return routing_rpc("GET", "replica-stats")
    if get_core_mode() != "inprocess":
        return {"available": False, "state": "absent", "master_count": 0, "sub_player_count": 0, "total_active_replicas": 0, "total_replica_bytes": 0, "pools": [], "jit": {}, "share_pool": {}}
    from app.services.playback_replica.materialize import get_multi_account_topology_stats as _get_stats
    return {"available": True, "state": "ok", **_get_stats(db)}
def trigger_playback_replica_lru_cleanup(*, synchronous: bool = False) -> dict[str, Any]:
    if get_core_mode() == "external":
        return routing_rpc("POST", "replica-cleanup", synchronous=synchronous)
    require_inprocess("子号副本 LRU 配额清理")
    from app.services.playback_replica.lifecycle import submit_lru_cleanup_job
    return submit_lru_cleanup_job(synchronous=synchronous)
def run_playback_replica_lru_cleanup_sync() -> dict[str, Any]:
    if get_core_mode() == "external":
        return routing_rpc("POST", "replica-cleanup")
    require_inprocess("子号副本热冷自动清理")
    from app.services.playback_replica.lifecycle import run_sub_player_lru_cleanup
    return run_sub_player_lru_cleanup()
def start_playback_replica_maintenance() -> dict[str, Any]:
    if get_core_mode() != "inprocess": return {"ok": False, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE"}
    from app.services.playback_replica.lifecycle import start_wave2_playback_replica_maintenance
    return start_wave2_playback_replica_maintenance()
def stop_playback_replica_maintenance() -> None:
    if get_core_mode() != "inprocess": return
    from app.services.playback_replica.lifecycle import stop_playback_replica_maintenance
    stop_playback_replica_maintenance()
def preview_strm_hits_for_cloud_targets(db: Session, *, account_id: int, items: list[dict[str, Any]]) -> dict[str, Any]:
    if get_core_mode() == "absent": return {"ok": False, "strm_files": [], "strm_file_count": 0, "strm_rel_paths": [], "skipped": True}
    from app.services.dl302_strm_parts.incremental_ops import preview_strm_hits_for_cloud_targets as _preview
    return _preview(db, account_id=account_id, items=items)

def evict_gc_reclaimed_sources_to_dormant(reclaimed_pairs, **kwargs):
    require_inprocess("CAS 副本回收")
    from app.services.native_cas.lifecycle import evict_gc_reclaimed_sources_to_dormant as evict
    return evict(reclaimed_pairs, **kwargs)

def cas_rapid_drive_types():
    if get_core_mode() != "inprocess": return ()
    from app.services.cas_rapid_upload import RAPID_UPLOAD_DRIVES
    return RAPID_UPLOAD_DRIVES
