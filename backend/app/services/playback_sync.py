"""v2.46.1: 302 播放数据面（:8001）与控制面（:8000）双进程物理隔离协同与跨进程热同步。"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Any

import requests
from sqlalchemy import func, select

from app.core.internal_token import build_internal_auth_headers
from app.core.settings import settings

logger = logging.getLogger(__name__)


def get_app_role() -> str:
    raw = str(os.getenv("APP_ROLE") or getattr(settings, "app_role", "all") or "all").strip().lower()
    if raw in {"control", "playback", "all"}:
        return raw
    return "all"


def is_dual_process_enabled() -> bool:
    raw = str(os.getenv("DUAL_PROCESS_PLAYBACK", "1") or "1").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    return bool(getattr(settings, "dual_process_playback", True))


def is_playback_role() -> bool:
    return get_app_role() == "playback"


def is_control_with_split_playback() -> bool:
    return get_app_role() == "control" and is_dual_process_enabled()


def get_playback_internal_url() -> str:
    raw = (
        str(os.getenv("CORE_BASE_URL") or "").strip()
        or str(os.getenv("PLAYBACK_INTERNAL_URL") or "").strip()
        or str(getattr(settings, "playback_internal_url", "http://127.0.0.1:8001") or "http://127.0.0.1:8001").strip()
    )
    return raw.rstrip("/")


def _is_external_playback_sync() -> bool:
    """判定当前是否经外部回环 HTTP 同步至核心边车（双进程控制面或显式配置 CORE_BASE_URL）。"""
    return is_control_with_split_playback() or bool(str(os.getenv("CORE_BASE_URL") or "").strip())


def _is_local_core_available_lazy() -> bool:
    """延迟查询本进程是否存在可用本地核心（严禁模块顶层循环导入 core_client）。"""
    from app.services import core_client

    return core_client.is_local_core_available()


def apply_local_playback_invalidation(
    *,
    reload_reverse_proxy: bool = False,
    clear_dl2_cache: bool = False,
    clear_head_cache: bool = False,
    accel_only: bool = False,
    account_id: int | None = None,
    drive_type: str | None = None,
    account_name: str | None = None,
    old_account_name: str | None = None,
    evict_account_links: bool = False,
    account_deleted: bool = False,
    invalidate_accounts: bool = False,
    accounts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """在当前进程内执行播放缓存/路由策略/适配器缓存与可选反代热同步（M-11: 必清负缓存、支持改名双清、删号清路由、批量合并失效）。"""
    from app.services import dl2_stream_proxy, playback_accel

    head_cache_cleared: dict[str, Any] | None = None
    if clear_head_cache:
        ram_cleared = int(dl2_stream_proxy.range_block_cache.clear() or 0)
        disk_res = playback_accel.clear_head_cache()
        head_cache_cleared = {
            "removed_files": int(disk_res.get("removed_files") or 0),
            "freed_bytes": int(disk_res.get("freed_bytes") or 0),
            "ram_cleared": ram_cleared,
        }
        # 若本次仅请求清理片头与内存范围缓存，不顺带重启 :8097 或清空全量 302 路由缓存
        if (
            not reload_reverse_proxy
            and not clear_dl2_cache
            and not accel_only
            and account_id is None
            and not drive_type
            and not account_name
            and not invalidate_accounts
            and not accounts
        ):
            return {
                "ok": True,
                "role": get_app_role(),
                "reverse_proxy_reloaded": False,
                "head_cache_cleared": head_cache_cleared,
            }

    if accel_only:
        # R3-3: 仅失效片头加速配置缓存，绝不误重启 :8097 或清空全量 302 直链/反代缓存
        playback_accel.invalidate_accel_config_cache()
        return {
            "ok": True,
            "role": get_app_role(),
            "reverse_proxy_reloaded": False,
            **({"head_cache_cleared": head_cache_cleared} if head_cache_cleared is not None else {}),
        }

    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.services import dl2_redirect, dl2_reverse_proxy
    from app.services.dl2_redirect_parts.pool_cache import (
        dl2_account_snapshot,
        dl2_path_meta_cache,
        evict_account_adapter_everywhere,
    )
    from app.services.dl2_redirect_parts.router import dl2_account_router
    from app.services.dl2_redirect_parts.primitives import clear_head_meta_cache

    # B-1 & M-5: 全局播放失效时同步清空反代 PlaybackInfo 0-RTT 热缓存与 HEAD 缓存
    dl2_reverse_proxy.clear_pb_source_cache()
    if reload_reverse_proxy or clear_dl2_cache:
        playback_accel.invalidate_accel_config_cache()
    if clear_dl2_cache:
        clear_head_meta_cache()
        from app.services import native_cas

        native_cas.clear_rematerialize_cooldown()

    def _evict_single_account(
        aid: int,
        dt: str | None,
        aname: str | None,
        old_aname: str | None,
        *,
        evict_links: bool,
        deleted: bool,
    ) -> None:
        clean_dt = str(dt or "").strip() or None
        clean_aname = str(aname or "").strip() or None
        clean_old = str(old_aname or "").strip() or None
        evict_account_adapter_everywhere(
            aid,
            drive_type=clean_dt,
            account_name=clean_aname,
        )
        if clean_old and clean_old != clean_aname:
            AdapterFactory.clear_cache(drive_type=clean_dt, account_name=clean_old)
        dl2_path_meta_cache.evict_account(aid)
        # M-11: 无论是否清直链，均必须同步清理负缓存（防同网盘过期 404/无账号 负缓存残留）
        dl2_redirect.dl2_negative_cache.clear()
        if evict_links:
            dl2_redirect.dl2_link_cache.evict_account(aid)
        if deleted:
            dl2_account_router.remove_account(aid)

    batch_items = [x for x in (accounts or []) if isinstance(x, dict)]
    if reload_reverse_proxy or (clear_dl2_cache and account_id is None and not batch_items):
        dl2_redirect.invalidate_dl2_routing_policy_cache()

    if batch_items:
        for item in batch_items:
            raw_id = item.get("account_id")
            if raw_id is None:
                continue
            _evict_single_account(
                int(raw_id),
                item.get("drive_type"),
                item.get("account_name"),
                item.get("old_account_name"),
                evict_links=bool(clear_dl2_cache or evict_account_links or item.get("evict_account_links")),
                deleted=bool(account_deleted or item.get("account_deleted")),
            )
        # 账号集合变化时清空对应驱动或全量账号快照与负缓存
        if invalidate_accounts:
            dl2_account_snapshot.invalidate()
            dl2_redirect.dl2_negative_cache.clear()
    elif account_id is not None:
        _evict_single_account(
            int(account_id),
            drive_type,
            account_name,
            old_account_name,
            evict_links=bool(clear_dl2_cache or evict_account_links),
            deleted=bool(account_deleted),
        )
    else:
        dl2_redirect.invalidate_dl2_routing_policy_cache()
        need_acc_refresh = bool(drive_type or account_name or clear_dl2_cache or invalidate_accounts)
        if need_acc_refresh:
            dl2_redirect.dl2_adapter_cache.clear()
            dl2_account_snapshot.invalidate(drive_type=str(drive_type or "").strip() or None)
            dl2_path_meta_cache.clear()
            dl2_redirect.dl2_negative_cache.clear()
        if clear_dl2_cache:
            dl2_redirect.dl2_link_cache.clear()
        if need_acc_refresh:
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
    if reload_reverse_proxy and dl2_reverse_proxy.is_reverse_proxy_enabled():
        try:
            dl2_reverse_proxy.reload_reverse_proxy()
            rp_reloaded = True
        except Exception as exc:
            logger.warning("playback reverse proxy reload failed: %s", exc)
    # B-M3: 主动热同步后立即刷新本地 watcher 指纹，彻底消除 5s 后二次重载 :8097 与误清 dl2_link_cache
    try:
        playback_state_watcher.refresh_local_stamps()
    except Exception as stamp_exc:
        logger.debug("playback refresh_local_stamps skipped: %s", stamp_exc)
    return {
        "ok": True,
        "role": get_app_role(),
        "reverse_proxy_reloaded": rp_reloaded,
        **({"head_cache_cleared": head_cache_cleared} if head_cache_cleared is not None else {}),
    }


def notify_playback_sync(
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
    return_detail: bool = False,
) -> bool | dict[str, Any]:
    """控制面写配置/改账号后通知播放面热失效（单进程模式直接本地执行，双进程模式走单次合并回环推送）。"""
    external_sync = _is_external_playback_sync()
    if clear_head_cache and not (
        reload_reverse_proxy
        or clear_dl2_cache
        or accel_only
        or account_id is not None
        or drive_type
        or account_name
        or invalidate_accounts
        or accounts
    ):
        if not external_sync:
            if not _is_local_core_available_lazy():
                if return_detail:
                    return {"ok": False, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE"}
                return False
            local_res = apply_local_playback_invalidation(clear_head_cache=True)
            return local_res if return_detail else True
        url = f"{get_playback_internal_url()}/api/dl2/internal/sync"
        try:
            resp = requests.post(
                url,
                json={"clear_head_cache": True},
                headers=build_internal_auth_headers(),
                timeout=(0.6, 3.0),
                proxies={"http": None, "https": None},
            )
            ok = 200 <= resp.status_code < 300
            if return_detail:
                data = resp.json() if (ok and resp.content) else {}
                if isinstance(data, dict) and ok:
                    return {**data, "ok": True}
                return {"ok": False, "error": f"HTTP {resp.status_code}"}
            return ok
        except Exception as exc:
            logger.warning("回环通知播放面 :8001 清空片头缓存失败: %s", exc)
            if return_detail:
                return {"ok": False, "error": str(exc)[:140]}
            return False

    if accel_only:
        # R3-3: 单进程模式下 save_accel_config 已刷新进程缓存，严禁反向清空；双进程/CORE_BASE_URL 仅轻量通知远端失效 accel 缓存
        if not external_sync:
            return True
        url = f"{get_playback_internal_url()}/api/dl2/internal/sync"
        try:
            resp = requests.post(
                url,
                json={"accel_only": True},
                headers=build_internal_auth_headers(),
                timeout=(0.6, 1.5),
                proxies={"http": None, "https": None},
            )
            return 200 <= resp.status_code < 300
        except Exception as exc:
            logger.warning("回环通知播放面 :8001 失效播放加速缓存失败（播放面将在 5s 内自动轮询收敛）: %s", exc)
            return False

    if clear_dl2_cache or reload_reverse_proxy:
        try:
            from app.services.edge_gateway import schedule_edge_invalidation

            schedule_edge_invalidation(
                event=("account_changed" if (account_id or drive_type or accounts) else "policy_changed"),
                drive_type=drive_type or "",
                account_id=int(account_id or 0),
                paths=[],
                clear_all=True,
            )
        except Exception as edge_exc:
            logger.debug("edge webhook notify_playback_sync skipped err=%s", edge_exc)

    if not external_sync:
        if not _is_local_core_available_lazy():
            if return_detail:
                return {"ok": False, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE"}
            return False
        res_local = apply_local_playback_invalidation(
            reload_reverse_proxy=reload_reverse_proxy,
            clear_dl2_cache=clear_dl2_cache,
            clear_head_cache=clear_head_cache,
            account_id=account_id,
            drive_type=drive_type,
            account_name=account_name,
            old_account_name=old_account_name,
            account_deleted=account_deleted,
            invalidate_accounts=invalidate_accounts,
            accounts=accounts,
        )
        return res_local if return_detail else True

    # 本地也顺手清理策略缓存（仅当本地核心模块存在时，避免纯 Shell 物理移除 dl2_redirect 后 ImportError）
    if _is_local_core_available_lazy():
        from app.services import dl2_redirect

        dl2_redirect.invalidate_dl2_routing_policy_cache()

    url = f"{get_playback_internal_url()}/api/dl2/internal/sync"
    payload: dict[str, Any] = {
        "reload_reverse_proxy": bool(reload_reverse_proxy),
        "clear_dl2_cache": bool(clear_dl2_cache),
        "clear_head_cache": bool(clear_head_cache),
        "account_id": int(account_id) if account_id is not None else None,
        "drive_type": str(drive_type or "").strip() or None,
        "account_name": str(account_name or "").strip() or None,
        "old_account_name": str(old_account_name or "").strip() or None,
        "account_deleted": bool(account_deleted),
        "invalidate_accounts": bool(invalidate_accounts),
        "accounts": list(accounts) if accounts else None,
    }
    read_timeout = 15.0 if reload_reverse_proxy else 1.5
    try:
        resp = requests.post(
            url,
            json=payload,
            headers=build_internal_auth_headers(),
            timeout=(0.6, read_timeout),
            proxies={"http": None, "https": None},
        )
        ok = 200 <= resp.status_code < 300
        if return_detail:
            data = resp.json() if (ok and resp.content) else {}
            if isinstance(data, dict) and ok:
                return {**data, "ok": True}
            return {"ok": False, "error": f"HTTP {resp.status_code}"}
        return ok
    except Exception as exc:
        logger.warning("回环通知播放面 :8001 热同步失败（播放面将在 5s 内自动轮询收敛）: %s", exc)
        if return_detail:
            return {"ok": False, "error": str(exc)[:140]}
        return False


def probe_playback_process(*, timeout: float = 2.0) -> dict[str, Any]:
    """供控制面 /api/health/probes 真实探测独立播放进程 :8001 存活与反代状态，拒绝伪绿。"""
    t0 = time.monotonic()
    url = f"{get_playback_internal_url()}/api/dl2/internal/health"
    try:
        resp = requests.get(
            url,
            headers=build_internal_auth_headers(),
            timeout=(min(1.0, timeout), timeout),
            proxies={"http": None, "https": None},
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code != 200:
            return {
                "ok": False,
                "reachable": False,
                "latency_ms": latency_ms,
                "error": f"HTTP {resp.status_code}",
            }
        data = resp.json() if resp.content else {}
        is_ok = bool(data.get("ok", True))
        detail_err: str | None = None
        if not is_ok and isinstance(data, dict):
            rp = data.get("reverse_proxy") if isinstance(data.get("reverse_proxy"), dict) else {}
            rp_err = str(rp.get("last_error") or "").strip()
            if data.get("dl2_enabled") is False:
                detail_err = "DL2_ENABLED=0"
            elif rp_err:
                detail_err = f"反代异常：{rp_err[:100]}"
            elif rp.get("enabled"):
                detail_err = str(rp.get("note") or "可选反代监听异常")[:100]
            else:
                detail_err = "unhealthy"
        return {
            "ok": is_ok,
            "reachable": True,
            "latency_ms": latency_ms,
            "data": data,
            **({"error": detail_err} if detail_err else {}),
        }
    except Exception as exc:
        return {
            "ok": False,
            "reachable": False,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": str(exc)[:140],
        }


def fetch_playback_stats_snapshot(*, timeout: float = 1.5) -> dict[str, Any]:
    """聚合当前播放进程的 302/流式反代/负缓存运行时指标（双进程/CORE_BASE_URL 自动回环拉取，absent 态零崩溃）。"""
    if not _is_external_playback_sync():
        if not _is_local_core_available_lazy():
            return {"source": "absent", "available": False}
        from app.services.dl2_playback_probe import build_internal_playback_stats_snapshot

        snap = build_internal_playback_stats_snapshot()
        return {**snap, "source": "local"}

    url = f"{get_playback_internal_url()}/api/dl2/internal/stats"
    try:
        resp = requests.get(
            url,
            headers=build_internal_auth_headers(),
            timeout=(min(0.8, timeout), timeout),
            proxies={"http": None, "https": None},
        )
        if resp.status_code != 200:
            return {"source": "unreachable", "error": f"HTTP {resp.status_code}"}
        data = resp.json() if resp.content else {}
        if isinstance(data, dict):
            return {**data, "source": "playback_process"}
        return {"source": "unreachable", "error": "invalid_json_payload"}
    except Exception as exc:
        return {"source": "unreachable", "error": str(exc)[:140]}


_REMOTE_OVERLAY_LOCK = threading.Lock()
_REMOTE_OVERLAY_CACHE: tuple[float, dict[int, dict[str, Any]]] = (0.0, {})
_REMOTE_OVERLAY_TTL_SEC = 3.0


def _empty_runtime_overlay() -> dict[str, Any]:
    return {
        "in_cooldown": False,
        "cooldown_remaining_s": 0,
        "quota_exhausted": False,
        "daily_redirects": 0,
        "error_count": 0,
        "selected_count": 0,
    }


def get_playback_account_runtime_overlay(account_id: int) -> dict[str, Any]:
    """M-11: 读取单账号真实 302 路由冷却与日配额计数（双进程/CORE_BASE_URL 自动读远端 3s 缓存快照，absent 态返回 {}）。"""
    aid = int(account_id or 0)
    if not _is_external_playback_sync():
        if not _is_local_core_available_lazy():
            return {}
        from app.services.dl2_redirect_parts.router import dl2_account_router

        return dl2_account_router.get_account_runtime_overlay(aid)

    global _REMOTE_OVERLAY_CACHE
    now = time.monotonic()
    with _REMOTE_OVERLAY_LOCK:
        exp, cached_map = _REMOTE_OVERLAY_CACHE
        if now < exp:
            return dict(cached_map.get(aid) or _empty_runtime_overlay())

    snap = fetch_playback_stats_snapshot(timeout=1.0)
    next_map: dict[int, dict[str, Any]] = {}
    router_snap = snap.get("router") if isinstance(snap, dict) else None
    if isinstance(router_snap, dict):
        for item in router_snap.get("accounts") or []:
            if not isinstance(item, dict):
                continue
            item_aid = int(item.get("account_id") or 0)
            if item_aid <= 0:
                continue
            next_map[item_aid] = {
                "in_cooldown": bool(item.get("in_cooldown", False)),
                "cooldown_remaining_s": int(item.get("cooldown_remaining_s") or 0),
                "quota_exhausted": bool(item.get("quota_exhausted", False)),
                "daily_redirects": int(item.get("daily_redirects") or 0),
                "error_count": int(item.get("error_count") or 0),
                "selected_count": int(item.get("selected_count") or 0),
            }
    with _REMOTE_OVERLAY_LOCK:
        _REMOTE_OVERLAY_CACHE = (now + _REMOTE_OVERLAY_TTL_SEC, next_map)
    return dict(next_map.get(aid) or _empty_runtime_overlay())


_RP_HEAL_MAX_ATTEMPTS = 5
_RP_HEAL_BASE_BACKOFF = 10.0


class PlaybackStateWatcher:
    """播放面（:8001）5 秒轻量 DB 时间戳监听：即使控制面回环推送丢失，也保证 5 秒内自动收敛。"""

    def __init__(self, *, interval_sec: float = 5.0) -> None:
        self._interval = max(2.0, float(interval_sec))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._initialized: bool = False
        self._last_dl302_ts: str = ""
        self._last_dl_opt_sig: str = ""
        self._last_accel_sig: str = ""
        self._last_accounts_sig: str = ""
        # v2.54.0: 按账号细粒度指纹 {account_id: (name, drive_type, enabled, priority, cred_sig)}
        self._last_account_map: dict[int, tuple[str, str, int, int, str]] = {}
        self._last_poll_at: float = 0.0
        self._sync_count: int = 0
        self._last_rp_heal_at: float = 0.0
        self._rp_heal_attempts: int = 0

    def _read_db_stamps(self) -> tuple[str, dict[int, tuple[str, str, int, int, str]], str, str]:
        """v2.54.0 / B-M3: 拆分 proxy_sig（仅反代相关）与 dl_opt_sig（其余选项）及分账号内容指纹，避免非反代改动踢断 :8097。"""
        from sqlalchemy.exc import OperationalError
        from app.db.session import SessionLocal, is_lock_error
        from app.models.dl302_setting import DL302Setting
        from app.models.drive_account import DriveAccount
        from app.models.system_config import SystemConfig
        from app.services.dl302_settings import (
            DL302_INTRANET_CIDRS_KEY,
            DL302_STRM_ROOT_DIR_KEY,
            parse_dl302_config_kv,
        )
        from app.services.playback_config import ACCEL_CONFIG_KEY

        proxy_kv_keys = {DL302_INTRANET_CIDRS_KEY, DL302_STRM_ROOT_DIR_KEY}
        for attempt in range(4):
            try:
                with SessionLocal() as db:
                    dl_rows = db.execute(
                        select(
                            DL302Setting.id,
                            DL302Setting.config_kv,
                            DL302Setting.proxy_targets_json,
                        ).order_by(DL302Setting.id.asc())
                    ).all()
                    proxy_hash = hashlib.sha1()
                    opt_hash = hashlib.sha1()
                    for row in dl_rows:
                        kv_map = parse_dl302_config_kv(row[1])
                        proxy_kv_part = "|".join(f"{k}={kv_map.get(k, '')}" for k in sorted(proxy_kv_keys))
                        opt_kv_part = "|".join(
                            f"{k}={v}" for k, v in sorted(kv_map.items()) if k not in proxy_kv_keys
                        )
                        proxy_hash.update(f"{row[0]}|{proxy_kv_part}|{row[2] or ''}\n".encode("utf-8", errors="ignore"))
                        opt_hash.update(f"{row[0]}|{opt_kv_part}\n".encode("utf-8", errors="ignore"))
                    proxy_sig = f"{len(dl_rows)}:{proxy_hash.hexdigest()[:16]}"
                    dl_opt_sig = f"{len(dl_rows)}:{opt_hash.hexdigest()[:16]}"

                    # R3-3: 独立跟踪 playback_accel_config 指纹，不混入 dl_sig，避免修改片头加速误重启 :8097 与清空全量 302 缓存
                    accel_row = db.execute(
                        select(SystemConfig.updated_at, SystemConfig.config_json).where(
                            SystemConfig.config_key == ACCEL_CONFIG_KEY
                        )
                    ).first()
                    accel_sig = (
                        hashlib.sha1(f"{accel_row[0] or ''}|{accel_row[1] or ''}".encode("utf-8", errors="ignore")).hexdigest()[:16]
                        if accel_row is not None
                        else ""
                    )

                    acc_rows = db.execute(
                        select(
                            DriveAccount.id,
                            DriveAccount.name,
                            DriveAccount.drive_type,
                            DriveAccount.enabled,
                            DriveAccount.priority,
                            DriveAccount._cookie_stored,
                            DriveAccount._config_json_stored,
                        ).order_by(DriveAccount.id.asc())
                    ).all()
                    acc_map: dict[int, tuple[Any, ...]] = {}
                    for row in acc_rows:
                        aid = int(row[0])
                        name_s = str(row[1] or "")
                        dt_s = str(row[2] or "")
                        en_i = int(bool(row[3]))
                        prio_i = int(row[4] or 0)
                        c_raw = str(row[5] or "")
                        cfg_raw = str(row[6] or "")
                        cred_sig = hashlib.sha1(f"{len(c_raw)}:{c_raw}|{len(cfg_raw)}:{cfg_raw}".encode("utf-8", errors="ignore")).hexdigest()[:12]
                        # M-11: 单独计算不含高频轮换 OAuth 令牌的 Cookie/代理稳定指纹，既保证 2h 令牌续期不引发直链雪崩，又在换 Cookie/改代理时及时逐出热直链
                        stable_parts: list[str] = []
                        try:
                            from app.core.crypto import decrypt_secret
                            import json as _json

                            plain_cfg = decrypt_secret(cfg_raw) if cfg_raw else ""
                            parsed_cfg = _json.loads(plain_cfg) if plain_cfg and plain_cfg.lstrip().startswith("{") else {}
                            if isinstance(parsed_cfg, dict):
                                for sk in sorted(parsed_cfg.keys()):
                                    if sk in {"open_access_token", "open_refresh_token", "open_token_expires_at", "access_token", "refresh_token", "expires_at"}:
                                        continue
                                    stable_parts.append(f"{sk}={parsed_cfg.get(sk)}")
                        except Exception as sig_exc:
                            logger.debug("playback watcher parse stable config sig skipped aid=%s err=%s", aid, sig_exc)
                            stable_parts.append(f"raw:{len(cfg_raw)}")
                        stable_sig = hashlib.sha1("|".join(stable_parts).encode("utf-8", errors="ignore")).hexdigest()[:12]
                        acc_map[aid] = (name_s, dt_s, en_i, prio_i, cred_sig, stable_sig)
                    return proxy_sig, acc_map, accel_sig, dl_opt_sig
            except OperationalError as exc:
                if is_lock_error(exc) and attempt < 3:
                    if self._stop_event.wait(0.25 * (2 ** attempt)):
                        raise
                    continue
                raise
        return "", {}, "", ""

    def refresh_local_stamps(self) -> None:
        """B-M3: 在主动热同步完成后刷新本地缓存指纹，避免 5s 轮询触发重复重载与误清缓存。"""
        stamps = self._read_db_stamps()
        if len(stamps) >= 4:
            proxy_sig, acc_map, accel_sig, dl_opt_sig = stamps[0], stamps[1], stamps[2], stamps[3]
        elif len(stamps) == 3:
            proxy_sig, acc_map, accel_sig = stamps[0], stamps[1], stamps[2]
            dl_opt_sig = self._last_dl_opt_sig
        else:
            proxy_sig, acc_map = stamps[0], stamps[1]
            accel_sig = self._last_accel_sig
            dl_opt_sig = self._last_dl_opt_sig
        self._last_dl302_ts = proxy_sig
        self._last_dl_opt_sig = dl_opt_sig
        self._last_accel_sig = accel_sig
        self._last_account_map = dict(acc_map)
        self._last_accounts_sig = f"{len(acc_map)}:{hashlib.sha1(repr(sorted(acc_map.items())).encode('utf-8', errors='ignore')).hexdigest()[:16]}"
        self._initialized = True

    def _maybe_heal_reverse_proxy(self) -> None:
        """R3-4: 仅在无运行中监听（running=False）且为冷启/读库暂态错误时指数退避自愈，绝不踢断健康端口在播流与 WS。"""
        from app.services import dl2_reverse_proxy

        if not dl2_reverse_proxy.is_reverse_proxy_enabled():
            return
        if not dl2_reverse_proxy.is_reverse_proxy_transient_error():
            self._rp_heal_attempts = 0
            return
        if self._rp_heal_attempts >= _RP_HEAL_MAX_ATTEMPTS:
            return
        now_m = time.monotonic()
        if self._rp_heal_attempts > 0:
            wait_s = min(300.0, _RP_HEAL_BASE_BACKOFF * (2 ** (self._rp_heal_attempts - 1)))
            if self._last_rp_heal_at > 0.0 and (now_m - self._last_rp_heal_at) < wait_s:
                return
        self._last_rp_heal_at = now_m
        self._rp_heal_attempts += 1
        logger.info(
            "playback watcher detected reverse_proxy transient cold-start error, attempting auto-heal reload (%d/%d)",
            self._rp_heal_attempts,
            _RP_HEAL_MAX_ATTEMPTS,
        )
        try:
            dl2_reverse_proxy.reload_reverse_proxy()
            self._sync_count += 1
            if not dl2_reverse_proxy.is_reverse_proxy_transient_error():
                self._rp_heal_attempts = 0
        except Exception as exc:
            logger.warning("playback watcher reverse_proxy auto-heal failed: %s", exc)

    def poll_once(self) -> dict[str, bool]:
        """v2.54.0 / B-M3: 精准拆分 proxy_sig（重载 :8097）、dl_opt_sig（仅刷路由策略）、accel_sig 与单账号指纹。"""
        stamps = self._read_db_stamps()
        is_4tuple = len(stamps) >= 4
        if is_4tuple:
            proxy_sig, acc_map, accel_sig, dl_opt_sig = stamps[0], stamps[1], stamps[2], stamps[3]
        elif len(stamps) == 3:
            proxy_sig, acc_map, accel_sig = stamps[0], stamps[1], stamps[2]
            dl_opt_sig = self._last_dl_opt_sig
        else:
            proxy_sig, acc_map = stamps[0], stamps[1]  # 兼容历史单测 2-tuple monkeypatch
            accel_sig = self._last_accel_sig
            dl_opt_sig = self._last_dl_opt_sig
        self._last_poll_at = time.time()
        acc_sig = f"{len(acc_map)}:{hashlib.sha1(repr(sorted(acc_map.items())).encode('utf-8', errors='ignore')).hexdigest()[:16]}"
        if not self._initialized:
            self._last_dl302_ts = proxy_sig
            self._last_dl_opt_sig = dl_opt_sig
            self._last_accel_sig = accel_sig
            self._last_accounts_sig = acc_sig
            self._last_account_map = dict(acc_map)
            self._initialized = True
            self._maybe_heal_reverse_proxy()
            return {"dl_changed": False, "acc_changed": False}

        proxy_changed = proxy_sig != self._last_dl302_ts
        dl_opt_changed = (dl_opt_sig != self._last_dl_opt_sig) if is_4tuple else proxy_changed
        dl_changed = bool(proxy_changed or dl_opt_changed)
        accel_changed = accel_sig != self._last_accel_sig
        changed_ids: list[tuple[int, str, str, str | None, bool, bool]] = []
        all_ids = set(self._last_account_map.keys()) | set(acc_map.keys())
        for aid in sorted(all_ids):
            prev = self._last_account_map.get(aid)
            curr = acc_map.get(aid)
            if prev == curr:
                continue
            ref = curr or prev
            assert ref is not None
            is_deleted = curr is None
            old_name = prev[0] if (prev is not None and curr is not None and prev[0] != curr[0]) else None
            # M-11: 删除、禁用或稳定配置（Cookie/代理/路由设置）变更时淘汰该号热直链；例行 2h 令牌刷新（仅索引 4 变）不触发直链雪崩
            evict_links = (
                is_deleted
                or (prev is not None and curr is not None and curr[2] == 0 and prev[2] == 1)
                or (prev is not None and curr is not None and len(prev) >= 6 and len(curr) >= 6 and curr[5] != prev[5])
            )
            changed_ids.append((aid, ref[1], ref[0], old_name, evict_links, is_deleted))

        acc_changed = bool(changed_ids)
        if proxy_changed:
            logger.info("playback watcher detected reverse-proxy dl302 config change, reloading :8097")
            self._rp_heal_attempts = 0
            self._last_rp_heal_at = 0.0
            apply_local_playback_invalidation(
                reload_reverse_proxy=True,
                clear_dl2_cache=bool(dl_opt_changed),
            )
            self._sync_count += 1
        elif dl_opt_changed:
            logger.info("playback watcher detected non-proxy dl302 option change, invalidating routing cache only")
            apply_local_playback_invalidation(
                reload_reverse_proxy=False,
                clear_dl2_cache=False,
            )
            self._sync_count += 1
        else:
            if accel_changed:
                from app.services import playback_accel

                logger.info("playback watcher detected playback_accel config change, invalidating accel cache only")
                playback_accel.invalidate_accel_config_cache()
                self._sync_count += 1
            if acc_changed:
                logger.info(
                    "playback watcher detected per-account change count=%d ids=%s",
                    len(changed_ids),
                    [x[0] for x in changed_ids[:10]],
                )
                for aid, dt_s, name_s, old_name_s, evict_links, is_deleted in changed_ids:
                    apply_local_playback_invalidation(
                        reload_reverse_proxy=False,
                        clear_dl2_cache=False,
                        account_id=aid,
                        drive_type=dt_s,
                        account_name=name_s,
                        old_account_name=old_name_s,
                        evict_account_links=evict_links,
                        account_deleted=is_deleted,
                    )
                self._sync_count += 1
            self._maybe_heal_reverse_proxy()
        self._last_dl302_ts = proxy_sig
        self._last_dl_opt_sig = dl_opt_sig
        self._last_accel_sig = accel_sig
        self._last_accounts_sig = acc_sig
        self._last_account_map = dict(acc_map)
        return {"dl_changed": dl_changed, "acc_changed": acc_changed}

    def status(self) -> dict[str, Any]:
        return {
            "running": bool(self._thread is not None and self._thread.is_alive()),
            "initialized": bool(self._initialized),
            "interval_sec": self._interval,
            "sync_count": int(self._sync_count),
            "last_poll_at": round(self._last_poll_at, 3) if self._last_poll_at > 0 else None,
        }

    def _run_loop(self) -> None:
        backoff = self._interval
        while not self._stop_event.is_set():
            try:
                self.poll_once()
                backoff = self._interval
            except Exception as exc:
                logger.warning("playback watcher poll error (will retry in %.1fs): %s", backoff, exc)
                backoff = min(max(self._interval, backoff * 2.0), 30.0)
            if self._stop_event.wait(backoff):
                break

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._initialized = False
        try:
            self.poll_once()
        except Exception as exc:
            logger.debug("playback watcher initial stamp read failed: %s", exc)

        self._thread = threading.Thread(target=self._run_loop, name="playback-state-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


playback_state_watcher = PlaybackStateWatcher()
