"""F-068 首页聚合总览盘（15s 内存缓存 <300ms）+ R2-53 数据库体量与保留期清理维护接口。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import threading
import time
from typing import Any

from cachetools import TTLCache
from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    require_any_permission,
    require_permissions,
    require_permissions_scoped,
)
from app.core.permissions import DRIVE_ACCOUNT_READ, TASK_READ, TASK_WRITE
from app.core.settings import settings
from app.db.session import get_db, session_scope
from app.services.account_write_coordinator import snapshot_active_writes
from app.services.background_jobs import background_job_manager
from app.services.quick_search import search_workspace_entities
from app.services.retention_cleanup import run_retention_cleanup
from app.services.system_overview import (
    collect_db_table_counts,
    collect_overview_db_part,
    get_retention_status,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_PROCESS_START_MONO = time.monotonic()
_OVERVIEW_CACHE: TTLCache[int, dict[str, Any]] = TTLCache(maxsize=8, ttl=15)
_OVERVIEW_LOCK = threading.Lock()


def clear_overview_cache() -> None:
    with _OVERVIEW_LOCK:
        _OVERVIEW_CACHE.clear()


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.isoformat()


def _collect_overview_db_part(db: Session, *, hours: int = 24) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Any]:
    return collect_overview_db_part(db, hours=hours, process_start_mono=_PROCESS_START_MONO)


def _attach_overview_strm_disk_audit(
    payload: dict[str, Any],
    *,
    strm_summary: dict[str, Any],
    strm_cfg: dict[str, Any],
    last_sync_dt: Any,
) -> dict[str, Any]:
    """P1-R5: 在 DB 会话已关闭归还连接池后执行磁盘前缀轻量审计。"""
    if not strm_cfg:
        return payload
    try:
        from app.services.dl302_strm_parts.audit import audit_strm_prefixes_cached

        prefix_audit = audit_strm_prefixes_cached(config=strm_cfg, max_files=2000, max_seconds=2.5)
        strm_info = {
            "total_files": int(strm_summary.get("generated_file_count") or prefix_audit.get("total_files") or 0),
            "broken": int(prefix_audit.get("invalid_files") or 0),
            "prefix": prefix_audit.get("configured_prefix") or None,
            "mismatch": bool(prefix_audit.get("mismatch")),
            "truncated": bool(prefix_audit.get("truncated")),
            "last_sync_at": _iso(last_sync_dt),
        }
        payload["strm"] = strm_info
        if isinstance(payload.get("onboarding"), dict):
            payload["onboarding"]["strm_files"] = int(strm_info.get("total_files") or 0)
    except Exception as exc:
        logger.debug("overview strm disk audit failed: %s", exc)
    return payload


def _attach_overview_core_stats(payload: dict[str, Any]) -> dict[str, Any]:
    """v2.61.0 (M3): 在 DB 会话已关闭归还连接池后经 core_client 聚合播放面指标，零持 DB 跨外部 HTTP。"""
    dl2_info = dict(payload.get("dl2") or {})
    try:
        from app.services import core_client

        snap = core_client.fetch_core_stats(timeout=1.0)
        if isinstance(snap, dict) and snap.get("available"):
            dl2_info = {
                "enabled": bool(snap.get("enabled", True)),
                "p50_ms": snap.get("p50_ms"),
                "p95_ms": snap.get("p95_ms"),
                "sample_count": int(snap.get("sample_count") or 0),
                "hits": int(snap.get("hits") or 0),
                "misses": int(snap.get("misses") or 0),
                "resolve_count": int(snap.get("resolve_count") or 0),
                "warm_hit_ratio": snap.get("warm_hit_ratio"),
            }
        elif isinstance(snap, dict) and snap.get("source") == "absent":
            dl2_info["enabled"] = False
    except Exception as dl2_exc:
        logger.debug("overview dl2 snapshot failed: %s", dl2_exc)
    payload["dl2"] = dl2_info
    return payload


def _build_overview_payload(db: Session, *, hours: int = 24) -> dict[str, Any]:
    payload, strm_summary, strm_cfg, last_sync_dt = _collect_overview_db_part(db, hours=hours)
    try:
        db.close()
    except Exception as close_exc:
        logger.debug("overview close db before disk audit skipped: %s", close_exc)
    payload = _attach_overview_strm_disk_audit(
        payload,
        strm_summary=strm_summary,
        strm_cfg=strm_cfg,
        last_sync_dt=last_sync_dt,
    )
    return _attach_overview_core_stats(payload)


@router.get("/overview", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_system_overview(
    hours: int = Query(24, ge=1, le=720),
    refresh: bool = Query(False),
) -> dict[str, Any]:
    """F-068 / P1-R5: 聚合系统总览接口（短会话查库并退出后执行 STRM 轻量审计与 Core 指标拉取，15s 内存缓存）。"""
    if not refresh:
        with _OVERVIEW_LOCK:
            hit = _OVERVIEW_CACHE.get(hours)
        if hit is not None:
            queue = dict(hit.get("queue") or {})
            queue["active_writes"] = snapshot_active_writes()
            queue["background_jobs"] = background_job_manager.stats()
            return {**hit, "queue": queue, "cached": True}
    with session_scope(auto_commit=False) as db:
        payload, strm_summary, strm_cfg, last_sync_dt = _collect_overview_db_part(db, hours=hours)
    payload = _attach_overview_strm_disk_audit(
        payload,
        strm_summary=strm_summary,
        strm_cfg=strm_cfg,
        last_sync_dt=last_sync_dt,
    )
    payload = _attach_overview_core_stats(payload)
    with _OVERVIEW_LOCK:
        _OVERVIEW_CACHE[hours] = payload
    return payload


@router.get("/quick-search", dependencies=[Depends(require_any_permission(TASK_READ, DRIVE_ACCOUNT_READ))])
def get_quick_search(
    q: str = Query(default="", max_length=100),
    limit: int = Query(default=5, ge=1, le=10),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return search_workspace_entities(db, query=q, permissions=set(current.permissions or ()), limit_per_group=limit)


@router.get("/retention", dependencies=[Depends(require_permissions(TASK_READ))])
def get_system_retention(db: Session = Depends(get_db)) -> dict[str, Any]:
    """T21: 返回运行日志 / 历史文件记录 / 播放记录三项保留期配置与最近一次清理结果。"""
    return get_retention_status(db)


@router.get("/db-size", dependencies=[Depends(require_permissions(TASK_READ))])
def get_system_db_size(db: Session = Depends(get_db)) -> dict[str, Any]:
    """R2-53 / T21: 返回核心高频增长表的当前行数统计及三项保留策略摘要。"""
    return collect_db_table_counts(db)


class MaintenanceCleanupIn(BaseModel):
    operation_logs_retention_days: int | None = Field(default=None, ge=1, le=3650)
    monitor_file_records_retention_days: int | None = Field(default=None, ge=1, le=3650)
    playback_records_retention_days: int | None = Field(default=None, ge=1, le=3650)
    dry_run: bool | None = None


@router.post("/maintenance/cleanup", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_maintenance_cleanup(
    operation_logs_retention_days: int | None = Query(default=None, ge=1, le=3650),
    monitor_file_records_retention_days: int | None = Query(default=None, ge=1, le=3650),
    playback_records_retention_days: int | None = Query(default=None, ge=1, le=3650),
    dry_run: bool | None = Query(default=None),
    payload: MaintenanceCleanupIn | None = Body(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """R2-53 / R2-57 / T21: 手动触发保留期清理，同时兼容 Query 参数与 JSON Body（任一传 dry_run=true 均生效，防止误真删）。"""
    eff_op_days = (
        payload.operation_logs_retention_days
        if (payload is not None and payload.operation_logs_retention_days is not None)
        else (operation_logs_retention_days if operation_logs_retention_days is not None else int(settings.operation_logs_retention_days))
    )
    eff_mfr_days = (
        payload.monitor_file_records_retention_days
        if (payload is not None and payload.monitor_file_records_retention_days is not None)
        else (monitor_file_records_retention_days if monitor_file_records_retention_days is not None else int(settings.monitor_file_records_retention_days))
    )
    eff_pb_days = (
        payload.playback_records_retention_days
        if (payload is not None and payload.playback_records_retention_days is not None)
        else (playback_records_retention_days if playback_records_retention_days is not None else int(settings.playback_records_retention_days))
    )
    if payload is not None and payload.dry_run is not None:
        eff_dry_run = bool(payload.dry_run) or bool(dry_run)
    else:
        eff_dry_run = bool(dry_run) if dry_run is not None else False
    return run_retention_cleanup(
        db,
        operation_logs_retention_days=eff_op_days,
        monitor_file_records_retention_days=eff_mfr_days,
        playback_records_retention_days=eff_pb_days,
        dry_run=eff_dry_run,
        trigger="manual",
    )


@router.get("/scheduler-calendar", dependencies=[Depends(require_permissions(TASK_READ))])
def get_scheduler_calendar(
    hours: int = Query(default=24, ge=1, le=168),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """T6: 聚合 APScheduler + 工作流 Cron + 三项调度器配置，输出 24h 热力条与分钟级冲突组（≥3 job/min）。"""
    from app.services.scheduler_calendar import build_scheduler_calendar

    return build_scheduler_calendar(db, hours=hours)
