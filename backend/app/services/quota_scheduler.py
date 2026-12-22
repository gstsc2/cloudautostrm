"""F-038 调度与配额中心：全局并发闸门 + 账号级 QPS 令牌桶 + 全局暂停开关。"""

from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import threading
import time
from typing import Any, Iterator

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.services.account_write_coordinator import normalize_account_key
from app.services.routing_v2.background_budget import background_slot, BudgetBusy, lanes
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

QUOTA_CONFIG_KEY = "quota_scheduler_config"

DEFAULT_QUOTA_CONFIG: dict[str, Any] = {
    "paused": False,
    "global_max_concurrency": 4,
    "default_qps": 2.0,
    "default_concurrency": 2,
    "account_overrides": {},
}

_STATE_LOCK = threading.Lock()
_CACHED_CONFIG: dict[str, Any] = dict(DEFAULT_QUOTA_CONFIG)
_GLOBAL_ACTIVE = 0
_ACCOUNT_ACTIVE: dict[str, int] = {}
_ACCOUNT_LAST_TS: dict[str, float] = {}
_THROTTLED_TOTAL = 0
_WAIT_QUEUE_DEPTH = 0


def _canon_account_key(raw: Any) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        return "default"
    # Saved overrides and the concurrency lane already carry the cloud prefix.
    if cleaned.casefold().startswith("cloud:"):
        return cleaned.casefold()[:128]
    return normalize_account_key(cleaned).casefold()[:128] or "default"


def _normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(raw or {})
    paused = bool(data.get("paused", data.get("scheduler_paused", False)))
    global_max = max(1, min(64, int(data.get("global_max_concurrency") or 4)))
    default_qps = max(0.2, min(50.0, float(data.get("default_qps") or data.get("per_account_qps") or 2.0)))
    default_conc = max(1, min(16, int(data.get("default_concurrency") or data.get("per_account_max_concurrency") or 2)))
    pause_reason = str(data.get("pause_reason") or "").strip()[:200]
    overrides_in = data.get("account_overrides")
    overrides: dict[str, dict[str, Any]] = {}
    if isinstance(overrides_in, dict):
        for k, v in overrides_in.items():
            raw_k = str(k or "").strip()[:128]
            if not raw_k or not isinstance(v, dict):
                continue
            key = _canon_account_key(raw_k)
            overrides[key] = {
                "qps": max(0.2, min(50.0, float(v.get("qps") or default_qps))),
                "concurrency": max(1, min(16, int(v.get("concurrency") or default_conc))),
                "paused": bool(v.get("paused", False)),
            }
    return {
        "paused": paused,
        "scheduler_paused": paused,
        "pause_reason": pause_reason,
        "global_max_concurrency": global_max,
        "default_qps": round(default_qps, 2),
        "per_account_qps": round(default_qps, 2),
        "default_concurrency": default_conc,
        "per_account_max_concurrency": default_conc,
        "account_overrides": overrides,
    }


def _apply_cached_config(cfg: dict[str, Any]) -> None:
    global _CACHED_CONFIG
    with _STATE_LOCK:
        _CACHED_CONFIG = dict(cfg)


def load_quota_config(db: Session) -> dict[str, Any]:
    raw = read_config_raw(db, QUOTA_CONFIG_KEY)
    parsed = raw if isinstance(raw, dict) else {}
    cfg = _normalize_config(parsed)
    # 同一未提交事务内写后再读（read-your-writes）不得提前污染全局内存缓存
    if not bool(getattr(db, "info", {}).get("_quota_dirty")):
        _apply_cached_config(cfg)
    return dict(cfg)


def save_quota_config(db: Session, patch: dict[str, Any]) -> dict[str, Any]:
    current = load_quota_config(db)
    clean_patch = {k: v for k, v in patch.items() if v is not None}
    if "scheduler_paused" in clean_patch and "paused" not in clean_patch:
        clean_patch["paused"] = clean_patch["scheduler_paused"]
    if "per_account_qps" in clean_patch and "default_qps" not in clean_patch:
        clean_patch["default_qps"] = clean_patch["per_account_qps"]
    if "per_account_max_concurrency" in clean_patch and "default_concurrency" not in clean_patch:
        clean_patch["default_concurrency"] = clean_patch["per_account_max_concurrency"]
    merged = {**current, **clean_patch}
    cfg = _normalize_config(merged)
    write_config_raw(db, QUOTA_CONFIG_KEY, cfg, commit=False)
    # v3.5.0 止血：配对注册 after_commit / after_rollback，回滚时立即摘除并清脏标记，杜绝延迟或同事务读污染全局缓存
    if db.in_transaction():
        db.info["_quota_dirty"] = True
        snapshot = dict(cfg)
        armed = {"ok": True}

        def _on_commit(session: Session) -> None:
            session.info.pop("_quota_dirty", None)
            if armed["ok"]:
                armed["ok"] = False
                _apply_cached_config(snapshot)
            if event.contains(session, "after_rollback", _on_rollback):
                event.remove(session, "after_rollback", _on_rollback)

        def _on_rollback(session: Session) -> None:
            session.info.pop("_quota_dirty", None)
            armed["ok"] = False
            if event.contains(session, "after_commit", _on_commit):
                event.remove(session, "after_commit", _on_commit)

        event.listen(db, "after_commit", _on_commit, once=True)
        event.listen(db, "after_rollback", _on_rollback, once=True)
    else:
        _apply_cached_config(cfg)
    return dict(cfg)


def is_scheduler_paused(db: Session | None = None) -> bool:
    if db is not None:
        return bool(load_quota_config(db).get("paused", False))
    with _STATE_LOCK:
        return bool(_CACHED_CONFIG.get("paused", False))


def get_runtime_status(db: Session | None = None) -> dict[str, Any]:
    cfg = load_quota_config(db) if db is not None else dict(_CACHED_CONFIG)
    with _STATE_LOCK:
        acct_active = {str(k): int(v) for k, v in _ACCOUNT_ACTIVE.items()}
        return {
            "ok": True,
            "config": cfg,
            "active_global": _GLOBAL_ACTIVE,
            "background": {k: v.status() for k, v in lanes.items()},
            "active_by_account": acct_active,
            "tracked_accounts": len(acct_active),
            "runtime": {
                "paused": bool(cfg.get("paused", False)),
                "global_active": _GLOBAL_ACTIVE,
                "wait_queue_depth": _WAIT_QUEUE_DEPTH,
                "throttled_total": _THROTTLED_TOTAL,
                "account_active": dict(_ACCOUNT_ACTIVE),
            },
        }


class SchedulerPaused(RuntimeError):
    pass


def wait_account_qps(account_key: str, *, deadline: float | None = None, qps_override: float | None = None) -> float:
    """按账号级 QPS 限流等待；返回实际等待秒数。"""
    global _THROTTLED_TOTAL
    key = _canon_account_key(account_key)
    with _STATE_LOCK:
        cfg = _CACHED_CONFIG
        ov = (cfg.get("account_overrides") or {}).get(key) or {}
        if ov.get("paused"):
            raise RuntimeError(f"账号配额已暂停：{key}")
        qps = float(qps_override or ov.get("qps") or cfg.get("default_qps") or 2.0)
        interval = 1.0 / max(0.2, qps)
        now = time.monotonic()
        last = _ACCOUNT_LAST_TS.get(key, now - interval)
        wait_sec = max(0.0, (last + interval) - now)
        if wait_sec > 0:
            _THROTTLED_TOTAL += 1
        if deadline is not None and now + wait_sec > deadline:
            raise TimeoutError("Account QPS deadline exceeded")
        _ACCOUNT_LAST_TS[key] = max(now, last + interval)
    if wait_sec > 0:
        time.sleep(wait_sec)
    return wait_sec


@contextmanager
def acquire_account_slot(account_key: str, *, timeout_seconds: float = 30.0) -> Iterator[None]:
    """全局 + 账号级并发闸门；获取后自动做一次 QPS 令牌等待。"""
    global _GLOBAL_ACTIVE, _WAIT_QUEUE_DEPTH, _THROTTLED_TOTAL
    key = _canon_account_key(account_key)
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    queued = acquired = False
    try:
        while True:
            with _STATE_LOCK:
                cfg = _CACHED_CONFIG
                if cfg.get("paused"):
                    raise SchedulerPaused("全局调度与配额中心已暂停")
                ov = (cfg.get("account_overrides") or {}).get(key) or {}
                if ov.get("paused"):
                    raise RuntimeError(f"账号「{key}」配额已暂停")
                g_max = int(cfg.get("global_max_concurrency") or 4)
                a_max = int(ov.get("concurrency") or cfg.get("default_concurrency") or 2)
                a_cur = int(_ACCOUNT_ACTIVE.get(key, 0))
                if _GLOBAL_ACTIVE < g_max and a_cur < a_max:
                    if queued:
                        _WAIT_QUEUE_DEPTH = max(0, _WAIT_QUEUE_DEPTH - 1)
                        queued = False
                    _GLOBAL_ACTIVE += 1
                    _ACCOUNT_ACTIVE[key] = a_cur + 1
                    acquired = True
                    break
                if not queued:
                    _WAIT_QUEUE_DEPTH += 1
                    _THROTTLED_TOTAL += 1
                    queued = True
            if time.monotonic() >= deadline:
                raise TimeoutError(f"获取账号并发配额超时（account={key}）")
            time.sleep(0.05)

        wait_account_qps(key, deadline=deadline)
        yield
    finally:
        with _STATE_LOCK:
            if queued:
                _WAIT_QUEUE_DEPTH = max(0, _WAIT_QUEUE_DEPTH - 1)
            if acquired:
                _GLOBAL_ACTIVE = max(0, _GLOBAL_ACTIVE - 1)
                nxt = max(0, _ACCOUNT_ACTIVE.get(key, 0) - 1)
                if nxt == 0:
                    _ACCOUNT_ACTIVE.pop(key, None)
                else:
                    _ACCOUNT_ACTIVE[key] = nxt


@contextmanager
def resolution_slot(aid, prewarm):
    from app.core.playback_contract import Dl2AdmissionDeniedError
    entered = False
    try:
        with (background_slot("prewarm") if prewarm else acquire_account_slot(str(aid), timeout_seconds=2)):
            entered = True
            yield
    except (RuntimeError, TimeoutError) as exc:
        if entered:
            raise
        paused = isinstance(exc, SchedulerPaused) or (isinstance(exc, BudgetBusy) and str(exc) == "scheduler_paused")
        reason = "scheduler_paused" if paused else (
            "slot_timeout" if isinstance(exc, TimeoutError) else "account_paused")
        raise Dl2AdmissionDeniedError(reason) from exc
