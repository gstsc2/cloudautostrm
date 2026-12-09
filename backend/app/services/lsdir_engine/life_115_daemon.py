"""v2.49.0: 115 生活事件可选高频实时监听守护线程（15–120 秒级感知 + O(1) 直写 STRM）。

特点：
1. 默认零开销：仅对显式开启 `life_realtime_enabled=True` 且已启用的 115 账号运行；无开启账号时低频静默休眠（0 次 API 调用）；
2. 安全防风控：严格遵守全局调度暂停、账号风控熔断冷却与活跃写锁避让，且底层自动享有 ProAPI ↔ WebAPI HTTP 405 双向容灾；
3. 支持热唤醒 `notify_config_changed()` 与优雅停机 `stop()`，并在 `/api/diagnostics/status` 与 `/115-life-status` 透出实时运行态。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from sqlalchemy import select

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount

logger = logging.getLogger(__name__)

MIN_REALTIME_INTERVAL_SECONDS = 15
MAX_REALTIME_INTERVAL_SECONDS = 120
DEFAULT_REALTIME_INTERVAL_SECONDS = 20
_IDLE_SLEEP_SECONDS = 30.0


def parse_realtime_interval_seconds(raw: Any, default: int = DEFAULT_REALTIME_INTERVAL_SECONDS) -> int:
    try:
        val = int(float(str(raw or default).strip()))
    except (TypeError, ValueError):
        val = default
    return max(MIN_REALTIME_INTERVAL_SECONDS, min(val, MAX_REALTIME_INTERVAL_SECONDS))


def _has_real_115_web_cookie(cfg: dict[str, Any] | None, raw_cookie: str | None = None) -> bool:
    """M-22: 统一检测真实 115 Web Cookie（含 UID/CID/SEID/KID），拒绝将纯 OpenAPI open_access_token 误判为网页 Cookie。"""
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter

    cfg_cookie = str((cfg or {}).get("cookie") or "").strip() if isinstance(cfg, dict) else ""
    fb_cookie = str(raw_cookie or "").strip()
    return bool(Cloud115Adapter._extract_real_web_cookie(cfg_cookie, fallback_cookie=fb_cookie))


def _parse_bool_flag(raw: Any, default: bool = False) -> bool:
    if raw is None or str(raw).strip() == "":
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


class Cloud115LifeRealtimeDaemon:
    """单线程轻量化 115 生活事件高频常驻监听守护器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_run_at: dict[int, float] = {}
        self._watched_accounts: list[dict[str, Any]] = []
        self._last_tick_at: float = 0.0
        self._total_polls: int = 0
        self._total_events_applied: int = 0

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._wake_event.clear()
            t = threading.Thread(target=self._run_loop, name="cloud115-life-realtime", daemon=True)
            self._thread = t
            t.start()
            return True

    def stop(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._stop_event.set()
            self._wake_event.set()
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            self._thread = None

    def notify_config_changed(self) -> None:
        self._wake_event.set()

    def cleanup_account_state(self, account_id: int) -> None:
        """v2.50.0 (m-04): 删除 115 账号时清理守护线程内存状态，避免残留。"""
        aid = int(account_id)
        with self._lock:
            self._last_run_at.pop(aid, None)
            self._watched_accounts = [a for a in self._watched_accounts if int(a.get("account_id") or 0) != aid]
        self._wake_event.set()

    def _load_realtime_accounts(self) -> list[dict[str, Any]]:
        from sqlalchemy.exc import OperationalError
        from app.db.session import SessionLocal, is_lock_error
        from app.services import quota_scheduler

        for attempt in range(4):
            try:
                items: list[dict[str, Any]] = []
                with SessionLocal() as db:
                    if quota_scheduler.is_scheduler_paused(db):
                        return []
                    rows = db.scalars(
                        select(DriveAccount).where(
                            DriveAccount.enabled.is_(True),
                            DriveAccount.drive_type == "115",
                        )
                    ).all()
                    for acc in rows:
                        cfg = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
                        if not _parse_bool_flag(cfg.get("life_realtime_enabled"), default=False):
                            continue
                        if not _has_real_115_web_cookie(cfg, acc.cookie):
                            continue
                        raw_ck = str(cfg.get("cookie") or acc.cookie or "").strip()
                        import hashlib as _hashlib

                        ck_hash = _hashlib.sha256(raw_ck.encode("utf-8", errors="ignore")).hexdigest()[:12]
                        iv_sec = parse_realtime_interval_seconds(cfg.get("life_realtime_interval_seconds"))
                        del_sync = _parse_bool_flag(cfg.get("life_delete_sync_strm"), default=False)
                        items.append(
                            {
                                "account_id": int(acc.id),
                                "account_name": str(acc.name or ""),
                                "cookie_hash": ck_hash,
                                "interval_seconds": iv_sec,
                                "delete_sync_strm": del_sync,
                            }
                        )
                return items
            except OperationalError as exc:
                if is_lock_error(exc) and attempt < 3:
                    if self._stop_event.wait(0.3 * (2 ** attempt)):
                        raise
                    continue
                raise
        return []

    def poll_once(self, *, now_mono: float | None = None) -> dict[str, Any]:
        """执行一轮高频巡检（同步可单测），返回下次建议等待秒数与本轮统计。"""
        from app.extensions.runtime.drive_op import account_health_gatekeeper
        from app.services.account_write_coordinator import find_overlapping_active_writes, normalize_account_key
        from app.services.lsdir_engine.delta_115 import run_115_life_delta_short_session

        cur_mono = float(now_mono if now_mono is not None else time.monotonic())
        self._last_tick_at = time.time()
        accounts = self._load_realtime_accounts()
        with self._lock:
            self._watched_accounts = [
                {
                    "account_id": a["account_id"],
                    "account_name": a["account_name"],
                    "interval_seconds": a["interval_seconds"],
                }
                for a in accounts
            ]
        if not accounts:
            return {"ran": 0, "watched": 0, "next_wait": _IDLE_SLEEP_SECONDS}

        ran = 0
        min_wait = _IDLE_SLEEP_SECONDS
        for acc in accounts:
            if self._stop_event.is_set():
                break
            acc_id = int(acc["account_id"])
            acc_name = str(acc["account_name"])
            iv_sec = float(acc["interval_seconds"])
            loop_now = float(now_mono if now_mono is not None else time.monotonic())
            last_at = self._last_run_at.get(acc_id, 0.0)
            elapsed = loop_now - last_at
            if last_at > 0.0 and elapsed < iv_sec:
                min_wait = min(min_wait, max(2.0, iv_sec - elapsed))
                continue

            # v2.54.0: 对齐 base_adapter 冷却键（兼容 115:<name> 与 115:<cookie_hash>）
            cd = account_health_gatekeeper.get_cooldown_remaining(f"115:{acc_name or acc_id}")
            if cd <= 0 and acc.get("cookie_hash"):
                cd = account_health_gatekeeper.get_cooldown_remaining(f"115:{acc['cookie_hash']}")
            if cd > 0:
                min_wait = min(min_wait, max(5.0, min(cd, iv_sec)))
                continue
            write_key = normalize_account_key(acc_name) if acc_name else f"cloud:id:{acc_id}"
            if find_overlapping_active_writes(write_key, "/"):
                min_wait = min(min_wait, 5.0)
                continue

            self._last_run_at[acc_id] = loop_now
            try:
                res = run_115_life_delta_short_session(acc_id, trigger_strm=True)
                ran += 1
                self._total_polls += 1
                self._total_events_applied += int(res.get("direct_ops") or 0) + int(res.get("refreshed_dirs") or 0)
            except Exception as exc:
                logger.warning("115 realtime life poll failed account_id=%s err=%s", acc_id, exc)
            min_wait = min(min_wait, iv_sec)

        return {"ran": ran, "watched": len(accounts), "next_wait": max(2.0, min(min_wait, _IDLE_SLEEP_SECONDS))}

    def _run_loop(self) -> None:
        # 启动后稍等 8 秒让主服务初始化完毕；整段包裹防初始化/锁异常静默退出
        if self._stop_event.wait(8.0):
            return
        err_backoff = 5.0
        while not self._stop_event.is_set():
            self._wake_event.clear()
            next_wait = _IDLE_SLEEP_SECONDS
            try:
                out = self.poll_once()
                next_wait = float(out.get("next_wait") or _IDLE_SLEEP_SECONDS)
                err_backoff = 5.0
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                logger.warning("115 realtime life daemon loop error (retry in %.1fs): %s", err_backoff, exc)
                next_wait = err_backoff
                err_backoff = min(err_backoff * 2.0, 60.0)
            if self._stop_event.is_set():
                break
            self._wake_event.wait(timeout=next_wait)

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = bool(self._thread is not None and self._thread.is_alive())
            watched = list(self._watched_accounts)
        return {
            "running": running,
            "watched_count": len(watched),
            "watched_accounts": watched,
            "last_tick_at": round(self._last_tick_at, 3) if self._last_tick_at else 0.0,
            "total_polls": int(self._total_polls),
            "total_events_applied": int(self._total_events_applied),
        }


life_115_realtime_daemon = Cloud115LifeRealtimeDaemon()
