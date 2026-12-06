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
    raw = str(os.getenv("PLAYBACK_INTERNAL_URL") or getattr(settings, "playback_internal_url", "http://127.0.0.1:8001") or "http://127.0.0.1:8001").strip()
    return raw.rstrip("/")


def apply_local_playback_invalidation(
    *,
    reload_reverse_proxy: bool = False,
    clear_dl2_cache: bool = False,
    account_id: int | None = None,
    drive_type: str | None = None,
    account_name: str | None = None,
) -> dict[str, Any]:
    """在当前进程内执行播放缓存/路由策略/适配器缓存与可选反代热同步。"""
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.services import dl2_redirect, dl2_reverse_proxy

    dl2_redirect.invalidate_dl2_routing_policy_cache()
    if account_id is not None:
        dl2_redirect.dl2_adapter_cache.pop(int(account_id))
    elif drive_type or account_name or clear_dl2_cache:
        dl2_redirect.dl2_adapter_cache.clear()
    if clear_dl2_cache:
        dl2_redirect.dl2_link_cache.clear()
        dl2_redirect.dl2_negative_cache.clear()
    elif account_id is not None or drive_type or account_name:
        dl2_redirect.dl2_negative_cache.clear()
    if drive_type or account_name or account_id is not None or clear_dl2_cache:
        AdapterFactory.clear_cache(
            drive_type=str(drive_type or "").strip() or None,
            account_name=str(account_name or "").strip() or None,
        )
    rp_reloaded = False
    if reload_reverse_proxy and dl2_reverse_proxy.is_reverse_proxy_enabled():
        try:
            dl2_reverse_proxy.reload_reverse_proxy()
            rp_reloaded = True
        except Exception as exc:
            logger.warning("playback reverse proxy reload failed: %s", exc)
    return {"ok": True, "role": get_app_role(), "reverse_proxy_reloaded": rp_reloaded}


def notify_playback_sync(
    *,
    reload_reverse_proxy: bool = False,
    clear_dl2_cache: bool = False,
    account_id: int | None = None,
    drive_type: str | None = None,
    account_name: str | None = None,
) -> bool:
    """控制面写配置/改账号后通知播放面热失效（单进程模式直接本地执行，双进程模式走回环推送）。"""
    if clear_dl2_cache or reload_reverse_proxy:
        try:
            from app.services.edge_gateway import schedule_edge_invalidation

            schedule_edge_invalidation(
                event=("account_changed" if (account_id or drive_type) else "policy_changed"),
                drive_type=drive_type or "",
                account_id=int(account_id or 0),
                paths=[],
                clear_all=True,
            )
        except Exception as edge_exc:
            logger.debug("edge webhook notify_playback_sync skipped err=%s", edge_exc)

    if not is_control_with_split_playback():
        apply_local_playback_invalidation(
            reload_reverse_proxy=reload_reverse_proxy,
            clear_dl2_cache=clear_dl2_cache,
            account_id=account_id,
            drive_type=drive_type,
            account_name=account_name,
        )
        return True

    # 本地也顺手清理策略缓存，保持控制面读一致性
    from app.services import dl2_redirect

    dl2_redirect.invalidate_dl2_routing_policy_cache()

    url = f"{get_playback_internal_url()}/api/dl2/internal/sync"
    payload = {
        "reload_reverse_proxy": bool(reload_reverse_proxy),
        "clear_dl2_cache": bool(clear_dl2_cache),
        "account_id": int(account_id) if account_id is not None else None,
        "drive_type": str(drive_type or "").strip() or None,
        "account_name": str(account_name or "").strip() or None,
    }
    try:
        resp = requests.post(url, json=payload, timeout=(0.6, 1.5))
        return 200 <= resp.status_code < 300
    except Exception as exc:
        logger.warning("回环通知播放面 :8001 热同步失败（播放面将在 5s 内自动轮询收敛）: %s", exc)
        return False


def probe_playback_process(*, timeout: float = 2.0) -> dict[str, Any]:
    """供控制面 /api/health/probes 真实探测独立播放进程 :8001 存活与反代状态，拒绝伪绿。"""
    t0 = time.monotonic()
    url = f"{get_playback_internal_url()}/api/dl2/internal/health"
    try:
        resp = requests.get(url, timeout=(min(1.0, timeout), timeout))
        latency_ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code != 200:
            return {
                "ok": False,
                "latency_ms": latency_ms,
                "error": f"HTTP {resp.status_code}",
            }
        data = resp.json() if resp.content else {}
        return {
            "ok": bool(data.get("ok", True)),
            "latency_ms": latency_ms,
            "data": data,
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": str(exc)[:140],
        }


def fetch_playback_stats_snapshot(*, timeout: float = 1.5) -> dict[str, Any]:
    """聚合当前播放进程的 302/流式反代/负缓存运行时指标（双进程模式自动从 :8001 回环拉取，拒绝伪绿）。"""
    if not is_control_with_split_playback():
        from app.services.dl2_playback_probe import build_internal_playback_stats_snapshot

        snap = build_internal_playback_stats_snapshot()
        return {**snap, "source": "local"}

    url = f"{get_playback_internal_url()}/api/dl2/internal/stats"
    try:
        resp = requests.get(url, timeout=(min(0.8, timeout), timeout))
        if resp.status_code != 200:
            return {"source": "unreachable", "error": f"HTTP {resp.status_code}"}
        data = resp.json() if resp.content else {}
        if isinstance(data, dict):
            return {**data, "source": "playback_process"}
        return {"source": "unreachable", "error": "invalid_json_payload"}
    except Exception as exc:
        return {"source": "unreachable", "error": str(exc)[:140]}


class PlaybackStateWatcher:
    """播放面（:8001）5 秒轻量 DB 时间戳监听：即使控制面回环推送丢失，也保证 5 秒内自动收敛。"""

    def __init__(self, *, interval_sec: float = 5.0) -> None:
        self._interval = max(2.0, float(interval_sec))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._initialized: bool = False
        self._last_dl302_ts: str = ""
        self._last_accounts_sig: str = ""
        self._last_poll_at: float = 0.0
        self._sync_count: int = 0

    def _read_db_stamps(self) -> tuple[str, str]:
        """v2.50.0 (M-18): 轻量内容 SHA1 指纹替代纯 1 秒精度 MAX(updated_at)，彻底消除同秒双写碰撞。"""
        from app.db.session import SessionLocal
        from app.models.dl302_setting import DL302Setting
        from app.models.drive_account import DriveAccount

        with SessionLocal() as db:
            dl_rows = db.execute(
                select(
                    DL302Setting.id,
                    DL302Setting.updated_at,
                    DL302Setting.config_kv,
                    DL302Setting.proxy_targets_json,
                ).order_by(DL302Setting.id.asc())
            ).all()
            dl_hash = hashlib.sha1()
            for row in dl_rows:
                dl_hash.update(f"{row[0]}|{row[1] or ''}|{row[2] or ''}|{row[3] or ''}\n".encode("utf-8", errors="ignore"))
            dl_sig = f"{len(dl_rows)}:{dl_hash.hexdigest()[:16]}"

            acc_rows = db.execute(
                select(
                    DriveAccount.id,
                    DriveAccount.name,
                    DriveAccount.drive_type,
                    DriveAccount.enabled,
                    DriveAccount.priority,
                    DriveAccount.runtime_status,
                    DriveAccount.updated_at,
                    DriveAccount.cookie,
                    DriveAccount.config_json,
                ).order_by(DriveAccount.id.asc())
            ).all()
            acc_hash = hashlib.sha1()
            for row in acc_rows:
                acc_hash.update(
                    f"{row[0]}|{row[1] or ''}|{row[2] or ''}|{int(bool(row[3]))}|{row[4] or 0}|{row[5] or ''}|{row[6] or ''}|{len(str(row[7] or ''))}:{hashlib.sha1(str(row[7] or '').encode('utf-8', errors='ignore')).hexdigest()[:8]}|{len(str(row[8] or ''))}:{hashlib.sha1(str(row[8] or '').encode('utf-8', errors='ignore')).hexdigest()[:8]}\n".encode(
                        "utf-8", errors="ignore"
                    )
                )
            acc_sig = f"{len(acc_rows)}:{acc_hash.hexdigest()[:16]}"
            return dl_sig, acc_sig

    def poll_once(self) -> dict[str, bool]:
        """v2.50.0 (M-18): 显式 _initialized 防空表 0->1 漏判，dl302 或账号变更均清理 /dl2/ 直链缓存。"""
        dl_ts, acc_sig = self._read_db_stamps()
        self._last_poll_at = time.time()
        if not self._initialized:
            self._last_dl302_ts = dl_ts
            self._last_accounts_sig = acc_sig
            self._initialized = True
            return {"dl_changed": False, "acc_changed": False}

        dl_changed = dl_ts != self._last_dl302_ts
        acc_changed = acc_sig != self._last_accounts_sig
        if dl_changed or acc_changed:
            logger.info(
                "playback watcher detected DB change dl302=%s accounts=%s, refreshing caches",
                dl_changed,
                acc_changed,
            )
            apply_local_playback_invalidation(
                reload_reverse_proxy=dl_changed,
                clear_dl2_cache=bool(acc_changed or dl_changed),
            )
            self._sync_count += 1
        self._last_dl302_ts = dl_ts
        self._last_accounts_sig = acc_sig
        return {"dl_changed": dl_changed, "acc_changed": acc_changed}

    def status(self) -> dict[str, Any]:
        return {
            "running": bool(self._thread is not None and self._thread.is_alive()),
            "initialized": bool(self._initialized),
            "interval_sec": self._interval,
            "sync_count": int(self._sync_count),
            "last_poll_at": round(self._last_poll_at, 3) if self._last_poll_at > 0 else None,
        }

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._initialized = False
        try:
            self.poll_once()
        except Exception as exc:
            logger.debug("playback watcher initial stamp read failed: %s", exc)

        def _loop() -> None:
            while not self._stop_event.wait(self._interval):
                try:
                    self.poll_once()
                except Exception as exc:
                    logger.debug("playback watcher poll error: %s", exc)

        self._thread = threading.Thread(target=_loop, name="playback-state-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


playback_state_watcher = PlaybackStateWatcher()
