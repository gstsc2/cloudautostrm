"""v3.0.0: 单 Python 控制面 ↔ Go 原生数据面双向 UDS `<10ms` 实时推送与缓存失效协同。"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from app.core.settings import settings

logger = logging.getLogger(__name__)

# v3.2.2 / v3.3.0 WP-9: PATCH /api/dl302/config 触发 Go 数据面直链缓存失效的配置键单一真相源
DL302_CACHE_INVALIDATING_KEYS: frozenset[str] = frozenset(
    {
        "dl2_url_token",
        "dl2_route_strategy",
        "dl2_default_master_policy",
        "dl2_sticky_scope",
        "dl2_jit_timeout_sec",
        "dl2_prefer_cached_account",
        "dl2_strm_drives",
        "intranet_cidrs",
        "pan123_transport",
        "guangya_transport",
        "quark_download_api",
        "quark_intranet_transport",
        "quark_play_mode",
        "quark_wan_streaming_enabled",
        "quark_lan_default_quality",
        "quark_wan_default_quality",
        "quark_streaming_fallback",
        "quark_m3u8_policy",
        "uc_download_api",
        "uc_intranet_transport",
        "uc_play_mode",
        "uc_wan_streaming_enabled",
        "uc_lan_default_quality",
        "uc_wan_default_quality",
        "uc_streaming_fallback",
        "uc_m3u8_policy",
    }
)
# v3.3.0 WP-9: 仅影响 Go 数据面策略快照而无需清空直链缓存的开关（<10ms 触发 push_dataplane_snapshot）
DL302_SNAPSHOT_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "block_download_endpoints",
        "strm_first_play_guard",
    }
)


def routing_preview_pool():
    """Only local playback engines can provide a live router snapshot."""
    from app.services import core_client
    if not core_client.is_local_core_available():
        core_client.raise_core_unavailable("本机路由预演")
    from app.services.dl2_redirect_parts import preview_pool
    return preview_pool


def get_app_role() -> str:
    raw = str(os.getenv("APP_ROLE") or getattr(settings, "app_role", "all") or "all").strip().lower()
    if raw in {"control", "all"}:
        return raw
    return "all"


def is_dual_process_enabled() -> bool:
    """v3.0.0 起由 Go 单二进制数据面替代双 Python 进程；此开关恒返回 False 以兼容旧调用方。"""
    return False


def is_playback_role() -> bool:
    return False


def is_control_with_split_playback() -> bool:
    return False


def get_playback_internal_url() -> str:
    raw = str(os.getenv("CORE_BASE_URL") or os.getenv("DATAPLANE_UDS_ADDR") or "").strip()
    return raw.rstrip("/")


def has_active_dataplane_gateway() -> bool:
    """Return True when an external or UDS Go dataplane gateway is configured."""
    if str(os.getenv("CORE_BASE_URL") or "").strip() or is_control_with_split_playback():
        return True
    try:
        from app.services import uds_control_service

        return bool(uds_control_service.get_dataplane_admin_addr())
    except Exception as exc:
        logger.debug("playback_sync has_active_dataplane_gateway skipped: %s", exc)
        return False


def fetch_suspected_untrusted_proxies() -> list[dict[str, Any]]:
    """Fail-soft bridge reading suspected_untrusted_proxies from Go /go-admin/v1/metrics."""
    if not _is_local_core_available_lazy():
        return []
    try:
        from app.services import uds_control_service as uds

        if not uds.get_dataplane_admin_addr():
            return []
        res = uds.call_dataplane_admin("GET", "/go-admin/v1/metrics", timeout=0.6)
    except Exception as exc:
        logger.debug("playback_sync fetch_suspected_untrusted_proxies skipped: %s", exc)
        return []
    if not isinstance(res, dict):
        return []
    items = res.get("suspected_untrusted_proxies")
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def validate_fleet_stream_cap_safe(db: Any, *, origin_proxy: Any, origin_env: str) -> None:
    """Open-Core safe bridge enforcing fleet-wide proxy concurrency conservation."""
    if not _is_local_core_available_lazy():
        from app.core.errors import bad_request

        orig_s = max(0, int(getattr(origin_proxy, "max_streams", 0) or 0)) if origin_env != "cloud_vps" else 0
        orig_m = max(0, int(getattr(origin_proxy, "max_mbps", 0) or 0)) if origin_env != "cloud_vps" else 0
        if orig_m > 0 and orig_s > 8:
            raise bad_request(
                "VALIDATION_ERROR",
                f"全集群中转并发路数合计已超过上限（当前已分配 {orig_s} 路 / 上限 8 路，剩余可分配 8 路），请调小其他节点或本机路数后再保存",
            )
        return
    from app.services.edge_gateway.runtime import validate_fleet_stream_cap

    validate_fleet_stream_cap(db, origin_proxy=origin_proxy, origin_env=origin_env)


def _is_local_core_available_lazy() -> bool:
    from app.services import core_client

    return core_client.is_local_core_available()


def apply_local_playback_invalidation(
    *,
    reload_reverse_proxy: bool = False,
    clear_dl2_cache: bool = False,
    clear_head_cache: bool = False,
    accel_only: bool = False,
    diagnostic_mode: bool | None = None,
    diagnostic_clear_logs: bool = False,
    account_id: int | None = None,
    drive_type: str | None = None,
    account_name: str | None = None,
    old_account_name: str | None = None,
    evict_account_links: bool = False,
    account_deleted: bool = False,
    invalidate_accounts: bool = False,
    accounts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """在单 Python 控制面执行进程内路由/适配器缓存失效，并 `<10ms` 推送 Go 数据面 `dataplane.sock`。"""
    diag_sync_res: dict[str, Any] | None = None
    if diagnostic_mode is not None or diagnostic_clear_logs:
        from app.services import diagnostics

        diag_sync_res = diagnostics.apply_playback_diagnostic_sync(
            enabled=diagnostic_mode,
            clear_logs=bool(diagnostic_clear_logs),
        )
        if not any(
            (reload_reverse_proxy, clear_dl2_cache, clear_head_cache, accel_only, account_id is not None, drive_type, account_name, invalidate_accounts, accounts)
        ):
            return {"ok": True, "role": get_app_role(), "reverse_proxy_reloaded": False, "diagnostic_sync": diag_sync_res}

    from app.services import uds_control_service as uds_svc

    head_cache_cleared: dict[str, Any] | None = None
    if clear_head_cache:
        head_cache_cleared = uds_svc.clear_dataplane_head_cache()
        if not any(
            (reload_reverse_proxy, clear_dl2_cache, accel_only, account_id is not None, drive_type, account_name, invalidate_accounts, accounts)
        ):
            return {"ok": True, "role": get_app_role(), "reverse_proxy_reloaded": False, "head_cache_cleared": head_cache_cleared}

    if accel_only:
        uds_svc.push_dataplane_snapshot()
        return {
            "ok": True,
            "role": get_app_role(),
            "reverse_proxy_reloaded": False,
            **({"head_cache_cleared": head_cache_cleared} if head_cache_cleared is not None else {}),
        }

    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.services import dl2_redirect
    from app.services.dl2_redirect_parts.pool_cache import (
        dl2_account_snapshot,
        dl2_path_meta_cache,
        evict_account_adapter_everywhere,
    )
    from app.services.dl2_redirect_parts.primitives import clear_head_meta_cache
    from app.services.dl2_redirect_parts.router import dl2_account_router

    if clear_dl2_cache:
        clear_head_meta_cache()
        from app.services import edge_gateway, native_cas

        edge_gateway.invalidate_edge_node_cache()
        native_cas.clear_rematerialize_cooldown()
        native_cas.invalidate_local_cas_file_count_cache()
        native_cas.reset_dl302_db_init_cache_for_tests()

    def _evict_one(aid: int, dt: str | None, aname: str | None, old_aname: str | None, *, evict_links: bool, deleted: bool) -> None:
        clean_dt = str(dt or "").strip() or None
        clean_aname = str(aname or "").strip() or None
        clean_old = str(old_aname or "").strip() or None
        evict_account_adapter_everywhere(aid, drive_type=clean_dt, account_name=clean_aname)
        if clean_old and clean_old != clean_aname:
            AdapterFactory.clear_cache(drive_type=clean_dt, account_name=clean_old)
        dl2_path_meta_cache.evict_account(aid)
        dl2_redirect.dl2_negative_cache.clear()
        if evict_links:
            dl2_redirect.dl2_link_cache.evict_account(aid)
        if deleted:
            dl2_account_router.remove_account(aid)
        uds_svc.evict_dataplane_cache(account_id=aid)

    batch_items = [x for x in (accounts or []) if isinstance(x, dict)]
    if reload_reverse_proxy or clear_dl2_cache:
        dl2_redirect.invalidate_dl2_routing_policy_cache()

    if batch_items:
        for item in batch_items:
            raw_id = item.get("account_id")
            if raw_id is None:
                continue
            _evict_one(
                int(raw_id),
                item.get("drive_type"),
                item.get("account_name"),
                item.get("old_account_name"),
                evict_links=bool(clear_dl2_cache or evict_account_links or item.get("evict_account_links")),
                deleted=bool(account_deleted or item.get("account_deleted")),
            )
        if invalidate_accounts:
            dl2_account_snapshot.invalidate()
            dl2_redirect.dl2_negative_cache.clear()
    elif account_id is not None:
        _evict_one(
            int(account_id),
            drive_type,
            account_name,
            old_account_name,
            evict_links=bool(clear_dl2_cache or evict_account_links),
            deleted=bool(account_deleted),
        )
    else:
        dl2_redirect.invalidate_dl2_routing_policy_cache()
        need_acc = bool(drive_type or account_name or clear_dl2_cache or invalidate_accounts)
        if need_acc:
            dl2_redirect.dl2_adapter_cache.clear()
            dl2_account_snapshot.invalidate(drive_type=str(drive_type or "").strip() or None)
            dl2_path_meta_cache.clear()
            dl2_redirect.dl2_negative_cache.clear()
        if clear_dl2_cache:
            dl2_redirect.dl2_link_cache.clear()
            uds_svc.evict_dataplane_cache(clear_all=True)
        if need_acc:
            AdapterFactory.clear_cache(
                drive_type=str(drive_type or "").strip() or None,
                account_name=str(account_name or "").strip() or None,
            )
            if old_account_name and old_account_name != account_name:
                AdapterFactory.clear_cache(
                    drive_type=str(drive_type or "").strip() or None,
                    account_name=str(old_account_name or "").strip() or None,
                )

    rp_reloaded = False
    snapshot_ack: dict[str, Any] = {}
    if reload_reverse_proxy or clear_dl2_cache or invalidate_accounts or account_deleted or account_id is not None or batch_items:
        push_res = uds_svc.push_dataplane_snapshot()
        rp_reloaded = isinstance(push_res, dict) and push_res.get("ok") is True
        if clear_dl2_cache and invalidate_accounts and uds_svc.get_dataplane_admin_addr():
            # /internal/sync returns this result directly. Only the serving
            # Core has access to its Go admin socket after a remote restore.
            applied = rp_reloaded and push_res.get("applied") is True
            metrics = uds_svc.fetch_dataplane_metrics(timeout=1.5) if applied else {}
            confirmed = metrics.get("ok") is True and all(
                key in push_res and metrics.get(key) == push_res[key] for key in ("boot_id", "version")
            )
            snapshot_ack = {
                "applied": applied,
                "license_policy": metrics.get("license_policy") if confirmed else None,
            }

    return {
        "ok": True,
        "role": get_app_role(),
        "reverse_proxy_reloaded": rp_reloaded,
        **snapshot_ack,
        **({"head_cache_cleared": head_cache_cleared} if head_cache_cleared is not None else {}),
        **({"diagnostic_sync": diag_sync_res} if diag_sync_res is not None else {}),
    }


def dataplane_configured():
    if is_control_with_split_playback() or os.getenv("CORE_BASE_URL"):
        return True
    if not _is_local_core_available_lazy():
        return False
    from app.services.uds_control_service import get_dataplane_admin_addr
    return bool(get_dataplane_admin_addr())


def clear_router_cooldown(db, account_id, *, clear_share=False):
    if _is_local_core_available_lazy():
        from app.services.dl2_redirect_parts.router import dl2_account_router
        dl2_account_router.clear_account(account_id, db=db)
        if clear_share:
            from app.services.playback_replica.share_pool import clear_share_cooldown
            clear_share_cooldown(db, account_id)


def clear_account_error_cooldown_on_probe_ok(
    *,
    account_id: int,
    drive_type: str,
    account_name: str,
) -> None:
    """v3.3.2 (P1-4 / R2-P0-2): 探活成功时经白名单桥接清除转存与 302 短期错误冷却（不动日配额上限）。"""
    clean_name = str(account_name or "").strip()
    clean_dt = str(drive_type or "").strip().lower()
    if clean_name:
        try:
            from app.services import account_selector

            account_selector.record_outcome(clean_name, ok=True)
        except Exception as exc:
            logger.debug("clear account_selector cooldown skipped account=%s err=%s", clean_name, exc)

    if _is_local_core_available_lazy():
        try:
            from app.services.dl2_redirect_parts.router import (
                DL2_DRIVE_TYPE_TO_KEY,
                dl2_account_router,
                record_dl2_auth_success,
            )

            dkey = DL2_DRIVE_TYPE_TO_KEY.get(clean_dt, clean_dt)
            from app.db.session import engine
            dl2_account_router.record_outcome(int(account_id), clean_name, dkey, ok=True, session_bind=engine)
            record_dl2_auth_success(int(account_id))
        except Exception as exc:
            logger.debug("clear dl2_account_router cooldown skipped account_id=%s err=%s", account_id, exc)

    try:
        from app.services import uds_control_service as uds_svc

        uds_svc.evict_dataplane_cache(account_id=int(account_id))
        uds_svc.push_dataplane_snapshot()
    except Exception as exc:
        logger.debug("sync dataplane after probe cooldown clear skipped account_id=%s err=%s", account_id, exc)


def notify_playback_sync(
    *,
    reload_reverse_proxy: bool = False,
    clear_dl2_cache: bool = False,
    clear_head_cache: bool = False,
    accel_only: bool = False,
    diagnostic_mode: bool | None = None,
    diagnostic_clear_logs: bool = False,
    account_id: int | None = None,
    drive_type: str | None = None,
    account_name: str | None = None,
    old_account_name: str | None = None,
    account_deleted: bool = False,
    invalidate_accounts: bool = False,
    accounts: list[dict[str, Any]] | None = None,
    return_detail: bool = False,
) -> bool | dict[str, Any]:
    """控制面写配置/改账号后热失效控制面缓存并 `<10ms` 推送 Go 数据面与 Edge Webhook。"""
    if (diagnostic_mode is not None or diagnostic_clear_logs) and not any(
        (reload_reverse_proxy, clear_dl2_cache, clear_head_cache, accel_only, account_id is not None, drive_type, account_name, invalidate_accounts, accounts)
    ):
        return {"ok": True, "skipped": True} if return_detail else True

    if not _is_local_core_available_lazy():
        if return_detail:
            return {"ok": False, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE"}
        return False

    if clear_dl2_cache or reload_reverse_proxy:
        try:
            from app.services import edge_gateway

            edge_gateway.invalidate_edge_node_cache()
            edge_gateway.schedule_edge_invalidation(
                event=("account_changed" if (account_id or drive_type or accounts) else "policy_changed"),
                drive_type=drive_type or "",
                account_id=int(account_id or 0),
                paths=[],
                clear_all=True,
            )
        except Exception as exc:
            logger.debug("edge webhook notify_playback_sync skipped err=%s", exc)

    res = apply_local_playback_invalidation(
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
    return res if return_detail else bool(res.get("ok", True))


def probe_playback_process(*, timeout: float = 2.0) -> dict[str, Any]:
    """探测实际负责播放的外置 Core 或本机 Go 数据面。"""
    from app.services import core_client

    if core_client.get_core_mode() == "external":
        probe = core_client.probe_core_health(timeout=timeout)
        data = probe.get("data")
        if probe.get("ok") is not True or not isinstance(data, dict):
            return {**probe, "ok": False}
        # The sidecar's Python license.effective_policy alone cannot
        # confirm what its Go process is currently enforcing.
        dp = data.get("dataplane")
        if "license_policy" not in data and isinstance(dp, dict):
            return {**probe, "data": {**data, "license_policy": dp.get("license_policy")}}
        return probe

    t0 = time.monotonic()
    if not _is_local_core_available_lazy():
        return {"ok": False, "reachable": False, "latency_ms": 0, "error": "CORE_ENGINE_UNAVAILABLE"}
    from app.services.uds_control_service import fetch_dataplane_metrics, get_dataplane_admin_addr

    if not get_dataplane_admin_addr():
        return {"ok": True, "reachable": True, "latency_ms": 0, "mode": "control_only", "data": {}}
    res = fetch_dataplane_metrics(timeout=timeout)
    latency_ms = int((time.monotonic() - t0) * 1000)
    if res.get("ok"):
        return {"ok": True, "reachable": True, "latency_ms": latency_ms, "mode": "go_dataplane", "data": res}
    return {
        "ok": False,
        "reachable": False,
        "latency_ms": latency_ms,
        "mode": "go_dataplane", "status": "unavailable", "available": False, "data": res,
        "error": str(res.get("error") or "dataplane_unreachable"),
    }


def fetch_playback_stats_snapshot(*, timeout: float = 1.5) -> dict[str, Any]:
    if not _is_local_core_available_lazy():
        return {"source": "absent", "available": False, "status": "unavailable", "ok": False}
    from app.services.dl2_playback_probe import build_internal_playback_stats_snapshot

    snap = build_internal_playback_stats_snapshot(timeout=timeout)
    return {"available": True, **snap, "source": "go_dataplane"}


def get_playback_account_runtime_overlay(account_id: int, *, db=None) -> dict[str, Any]:
    if not _is_local_core_available_lazy():
        return {}
    from app.services.dl2_redirect_parts.router import dl2_account_router

    if db is not None:
        dl2_account_router.hydrate_persisted_cooldowns(db)
    return dl2_account_router.get_account_runtime_overlay(int(account_id or 0))


def playback_account_limits(config):
    def limit(key, maximum, default=0, parse=int):
        try:
            value = parse(config.get(key, default))
        except (TypeError, ValueError, OverflowError):
            return default
        return max(0, min(maximum, value))

    return {
        "dl2_weight": limit("dl2_weight", 100, default=100),
        "dl2_max_qps": limit("dl2_max_qps", 50.0, default=0.0, parse=float),
        "dl2_daily_redirect_limit": limit("dl2_daily_redirect_limit", 1_000_000),
    }


_PLAYBACK_FIELDS = {
    "in_cooldown": False, "cooldown_remaining_s": 0, "quota_exhausted": False,
    "last_error": "", "vip_limited": False, "daily_redirects": 0,
    "daily_streamed_bytes": 0, "throttled": False, "throttle_detail": "",
}


def local_playback_overlays(db, account_ids):
    return {str(aid): get_playback_account_runtime_overlay(aid, db=db) for aid in account_ids}


def playback_account_fields(db, account_ids):
    """Read the owning router once per page, including split control deployments."""
    from app.core.errors import ApiError
    from app.core.net_safety import scrub_sensitive_text
    from app.services import core_client

    if not account_ids:
        return {}
    if core_client.get_core_mode() == "external":
        try:
            overlays = core_client.routing_rpc("GET", "accounts/playback-runtime", ids=account_ids)
        except ApiError as exc:
            logger.warning("Playback status unavailable status=%s", exc.http_status)
            overlays = {}
    else:
        overlays = local_playback_overlays(db, account_ids)
    result = {}
    for aid in account_ids:
        item = overlays.get(str(aid)) or {}
        fields = {"dl2_" + key: item.get(key, default) for key, default in _PLAYBACK_FIELDS.items()}
        if fields["dl2_last_error"] == "code=5113":
            fields["dl2_last_error"] = "账号今日播放流量已用完（5113）"
        else:
            fields["dl2_last_error"] = scrub_sensitive_text(fields["dl2_last_error"], max_len=160)
        result[aid] = fields
    return result


def sync_dl302_config_change(
    previous_config: dict[str, Any],
    config: dict[str, Any],
    fields_set: set[str],
) -> dict[str, Any]:
    """v3.3.0 WP-9: 按实际键值变化精准决定反代重载、Go LinkCache 驱逐与 <10ms 快照推送。"""
    changed_keys = {k for k in (fields_set or set()) if previous_config.get(k) != config.get(k)}
    proxy_reload_needed = bool(changed_keys & {"proxy_targets", "intranet_cidrs", "strm_root_dir"})
    clear_dl2_cache_needed = bool(changed_keys & DL302_CACHE_INVALIDATING_KEYS)
    snapshot_push_needed = bool(changed_keys & DL302_SNAPSHOT_ONLY_KEYS)
    if proxy_reload_needed or clear_dl2_cache_needed:
        notify_playback_sync(
            reload_reverse_proxy=proxy_reload_needed,
            clear_dl2_cache=clear_dl2_cache_needed,
        )
    elif snapshot_push_needed:
        notify_playback_sync(accel_only=True)
    return {
        "changed_keys": sorted(changed_keys),
        "proxy_reload_needed": proxy_reload_needed,
        "clear_dl2_cache_needed": clear_dl2_cache_needed,
        "snapshot_push_needed": snapshot_push_needed,
    }


def evict_playback_path_cache(*, drive_key: str, clean_path: str) -> bool:
    """v3.3.0 WP-3: 白名单桥接单路径直链缓存驱逐（硬断言非空防清空全站 Go LinkCache，兼容 OSS absent 态）。"""
    dkey = str(drive_key or "").strip().lower()
    cpath = str(clean_path or "").strip().lstrip("/")
    if not dkey or not cpath:
        logger.warning("evict_playback_path_cache refused empty target drive=%r path=%r", drive_key, clean_path)
        return False
    if not _is_local_core_available_lazy():
        return False
    try:
        from app.services import dl2_redirect

        lc = getattr(dl2_redirect, "dl2_link_cache", None)
        evict_fn = getattr(lc, "evict_path", None)
        if callable(evict_fn):
            evict_fn(cpath)
    except Exception as exc:
        logger.debug("evict_playback_path_cache local link_cache skipped: %s", exc)
    try:
        from app.services.uds_control_service import evict_dataplane_cache

        evict_dataplane_cache(drive=dkey, path=cpath, clear_all=False)
        return True
    except Exception as exc:
        logger.debug("evict_playback_path_cache dataplane skipped drive=%s path=%s err=%s", dkey, cpath, exc)
        return False


class _NoOpPlaybackStateWatcher:
    """v3.0.0 兼容占位：Go 数据面通过双向 UDS `<10ms` 推送 + 30s 兜底同步，无需 Python 5s 轮询线程。"""

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def refresh_local_stamps(self) -> None:
        return None

    def status(self) -> dict[str, Any]:
        return {"running": False, "initialized": True, "mode": "go_uds_push"}


playback_state_watcher = _NoOpPlaybackStateWatcher()


def invalidate_runtime_generation():
    from app.services.uds_control_service import invalidate_generation
    invalidate_generation()


def runtime_generation():
    from app.services.uds_control_service import runtime_generation as generation
    return generation()


def push_storage_snapshot(*, db):
    from app.services.uds_control_service import push_dataplane_snapshot

    return push_dataplane_snapshot(db=db)


def evict_storage_account(*, account_id):
    from app.services.uds_control_service import evict_dataplane_cache

    return evict_dataplane_cache(account_id=account_id)


def dispatch_storage_edge(**kwargs):
    from app.services.edge_gateway import dispatch_edge_invalidation

    return dispatch_edge_invalidation(**kwargs)
