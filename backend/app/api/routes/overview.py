"""F-068 首页聚合总览盘（15s 内存缓存 <300ms）+ R2-53 数据库体量与保留期清理维护接口。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import threading
import time
from typing import Any

from cachetools import TTLCache
from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.deps import require_permissions
from app.core.permissions import TASK_READ, TASK_WRITE
from app.core.settings import settings
from app.core.version import APP_VERSION
from app.db.session import get_db
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.playback_record import PlaybackRecord
from app.models.strm_sync_state import StrmSyncState
from app.models.task import Task
from app.models.workflow import Workflow, WorkflowRun
from app.services.background_jobs import background_job_manager
from app.services.dl302_strm import audit_strm_prefixes, get_dl302_strm_summary
from app.services.drive_accounts import list_drive_accounts, serialize_drive_account
from app.services.resource_search import get_last_health_snapshot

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


def _build_overview_payload(db: Session, *, hours: int = 24) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    since_naive = (now_utc - timedelta(hours=hours)).replace(tzinfo=None)

    # 1. Accounts & Storage
    from app.services.dl302_settings import DL302_SUPPORTED_DRIVE_TYPES, inspect_dl302_account_capability
    from app.services.drive_accounts import resolve_drive_account_config

    accounts = list_drive_accounts(db)
    serialized_accs = [serialize_drive_account(a) for a in accounts]
    active_count = sum(1 for a in serialized_accs if a.get("enabled") and a.get("runtime_status") == "active")
    inactive_count = sum(1 for a in serialized_accs if not (a.get("enabled") and a.get("runtime_status") == "active"))
    token_missing_302 = 0
    for acc_row in accounts:
        if not bool(getattr(acc_row, "enabled", False)):
            continue
        dt = str(getattr(acc_row, "drive_type", "") or "").strip().lower()
        if dt not in DL302_SUPPORTED_DRIVE_TYPES:
            continue
        cap = inspect_dl302_account_capability(acc_row)
        if not bool(cap.get("supports_302", True)):
            token_missing_302 += 1
            continue
        if dt == "cloud189":
            cfg = resolve_drive_account_config(acc_row)
            if not str(cfg.get("refresh_token") or cfg.get("refreshToken") or "").strip():
                token_missing_302 += 1
    used_bytes = sum(int(a.get("used_space") or 0) for a in serialized_accs if a.get("used_space") is not None)
    total_bytes = sum(int(a.get("total_space") or 0) for a in serialized_accs if a.get("total_space") is not None)
    used_ratio = round(used_bytes / total_bytes, 4) if total_bytes > 0 else None

    account_items = [
        {
            "id": a["id"],
            "name": a["name"],
            "drive_type": a["drive_type"],
            "runtime_status": a.get("runtime_status") or "unknown",
            "enabled": bool(a.get("enabled")),
            "priority": int(a.get("priority", 100) or 100),
            "used_ratio": a.get("usage_ratio"),
            "free_ratio": a.get("free_ratio"),
            "inflight": int(a.get("inflight") or 0),
            "cooldown_until": a.get("cooldown_until"),
            "last_error": a.get("last_error"),
        }
        for a in serialized_accs
    ]

    # 2. Monitor Sources & Organize
    sources_total = int(db.execute(select(func.count()).select_from(MonitorSource)).scalar() or 0)
    sources_enabled = int(
        db.execute(select(func.count()).select_from(MonitorSource).where(MonitorSource.enabled.is_(True))).scalar() or 0
    )
    org_tasks_total = int(db.execute(select(func.count()).select_from(MonitorOrganizeTask)).scalar() or 0)
    last_org_run = (
        db.execute(select(MonitorOrganizeRun).order_by(MonitorOrganizeRun.id.desc()).limit(1)).scalars().first()
    )
    last_org_payload: dict[str, Any] | None = None
    last_scan_at: str | None = None
    last_scan_files = 0
    if last_org_run is not None:
        stats: dict[str, Any] = {}
        try:
            stats = json.loads(last_org_run.stats_json or "{}")
        except Exception:
            stats = {}
        last_scan_at = _iso(last_org_run.finished_at or last_org_run.started_at)
        last_scan_files = int(stats.get("scanned_files") or stats.get("scanned") or 0)
        dur_ms = None
        if last_org_run.started_at and last_org_run.finished_at:
            dur_ms = max(0, int((last_org_run.finished_at - last_org_run.started_at).total_seconds() * 1000))
        last_org_payload = {
            "id": int(last_org_run.id),
            "status": str(last_org_run.status or ""),
            "started_at": _iso(last_org_run.started_at),
            "duration_ms": dur_ms,
            "applied": int(stats.get("applied") or 0),
            "skipped": int(stats.get("skipped") or 0),
            "failed": int(stats.get("failed") or 0),
        }

    # 3. Workflows
    wf_total = int(db.execute(select(func.count()).select_from(Workflow)).scalar() or 0)
    wf_enabled = int(db.execute(select(func.count()).select_from(Workflow).where(Workflow.enabled.is_(True))).scalar() or 0)
    last_wf_run = db.execute(select(WorkflowRun).order_by(WorkflowRun.id.desc()).limit(1)).scalars().first()
    last_wf_payload: dict[str, Any] | None = None
    if last_wf_run is not None:
        dur_ms = None
        if last_wf_run.started_at and last_wf_run.finished_at:
            dur_ms = max(0, int((last_wf_run.finished_at - last_wf_run.started_at).total_seconds() * 1000))
        last_wf_payload = {
            "id": int(last_wf_run.id),
            "status": str(last_wf_run.status or ""),
            "at": _iso(last_wf_run.finished_at or last_wf_run.started_at),
            "duration_ms": dur_ms,
        }

    # 4. Operation logs (window hours)
    oplog_total = int(
        db.execute(
            select(func.count()).select_from(OperationLog).where(OperationLog.started_at >= since_naive)
        ).scalar()
        or 0
    )
    oplog_success = int(
        db.execute(
            select(func.count())
            .select_from(OperationLog)
            .where(OperationLog.started_at >= since_naive, OperationLog.status == "success")
        ).scalar()
        or 0
    )
    oplog_failed = int(
        db.execute(
            select(func.count())
            .select_from(OperationLog)
            .where(OperationLog.started_at >= since_naive, OperationLog.status == "failed")
        ).scalar()
        or 0
    )
    from app.services import task_heartbeat, ui_ack

    ack_state = ui_ack.get_ack_state(db)
    acked_until_id = int(ack_state.get("until_id") or 0)
    oplog_failed_new = int(
        db.execute(
            select(func.count())
            .select_from(OperationLog)
            .where(
                OperationLog.started_at >= since_naive,
                OperationLog.status == "failed",
                OperationLog.id > acked_until_id,
            )
        ).scalar()
        or 0
    )
    recent_fail_rows = (
        db.execute(
            select(OperationLog)
            .where(OperationLog.status == "failed")
            .order_by(OperationLog.id.desc())
            .limit(5)
        )
        .scalars()
        .all()
    )
    recent_failures = [
        {
            "id": int(r.id),
            "module": r.module,
            "action": r.action,
            "summary": r.summary or r.error_message or "",
            "started_at": _iso(r.started_at),
        }
        for r in recent_fail_rows
    ]

    # R2-123：失败按模块聚合（前端「24h 异常」可直接下钻并按模块分组）
    by_module: list[dict[str, Any]] = []
    try:
        by_module_rows = db.execute(
            select(OperationLog.module, func.count())
            .where(
                OperationLog.started_at >= since_naive,
                OperationLog.status == "failed",
                OperationLog.id > acked_until_id,
            )
            .group_by(OperationLog.module)
            .order_by(func.count().desc())
            .limit(10)
        ).all()
        by_module = [{"module": (row[0] or ""), "count": int(row[1] or 0)} for row in by_module_rows]
    except Exception as exc:  # noqa: BLE001 聚合失败不影响总览
        logger.warning("overview: 失败按模块聚合失败：%s", exc)

    # 5. STRM (lightweight DB + manifest read only, never blocks on network)
    strm_info: dict[str, Any] = {"total_files": 0, "broken": 0, "prefix": None, "mismatch": False, "last_sync_at": None}
    try:
        strm_summary = get_dl302_strm_summary(db)
        prefix_audit = audit_strm_prefixes(db)
        last_sync_row = (
            db.execute(select(StrmSyncState).order_by(StrmSyncState.updated_at.desc()).limit(1)).scalars().first()
        )
        last_sync_dt = None
        if last_sync_row is not None:
            last_sync_dt = last_sync_row.last_incremental_at or last_sync_row.last_full_at or last_sync_row.updated_at
        strm_info = {
            "total_files": int(prefix_audit.get("total_files") or strm_summary.get("generated_file_count") or 0),
            "broken": int(prefix_audit.get("invalid_files") or 0),
            "prefix": prefix_audit.get("configured_prefix") or None,
            "mismatch": bool(prefix_audit.get("mismatch")),
            "last_sync_at": _iso(last_sync_dt),
        }
    except Exception as exc:
        logger.debug("overview strm summary failed: %s", exc)

    # 6. Resource search last known health snapshot (zero network I/O)
    health_snap = get_last_health_snapshot()
    search_sources = list((health_snap or {}).get("sources") or [])

    # 7. Running tasks / queue
    running_org = int(
        db.execute(
            select(func.count()).select_from(MonitorOrganizeRun).where(MonitorOrganizeRun.status == "running")
        ).scalar()
        or 0
    )
    running_wf = int(
        db.execute(select(func.count()).select_from(WorkflowRun).where(WorkflowRun.status == "running")).scalar() or 0
    )

    hb_snap = task_heartbeat.snapshot_active_tasks()

    # 8. T19.1: 通知渠道配置与启用计数（供首页横幅零额外请求展示）
    notify_configured = False
    notify_enabled_count = 0
    try:
        from app.services.notifications import legacy_notify
        from app.services.notifications.settings import get_or_create_notification_setting, load_notification_config

        n_item = get_or_create_notification_setting(db)
        n_cfg = load_notification_config(n_item)
        enabled_ids = legacy_notify.list_enabled_channel_ids(n_cfg)
        notify_enabled_count = len(enabled_ids)
        notify_configured = notify_enabled_count > 0
    except Exception as n_exc:
        logger.debug("overview notifications status failed: %s", n_exc)

    # 9. dl2 旁路 302 实时统计快照（零网络开销）
    dl2_info: dict[str, Any] = {
        "enabled": bool(getattr(settings, "dl2_enabled", True)),
        "p50_ms": None,
        "p95_ms": None,
        "sample_count": 0,
        "hits": 0,
        "misses": 0,
        "resolve_count": 0,
        "warm_hit_ratio": None,
    }
    try:
        from app.services.dl2_redirect import dl2_stats

        snap = dl2_stats.snapshot()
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
    except Exception as dl2_exc:
        logger.debug("overview dl2 snapshot failed: %s", dl2_exc)

    return {
        "generated_at": now_utc.isoformat(),
        "cached": False,
        "health": {
            "version": APP_VERSION,
            "db_connected": True,
            "uptime_seconds": int(time.monotonic() - _PROCESS_START_MONO),
        },
        "dl2": dl2_info,
        "notifications": {
            "configured": notify_configured,
            "enabled_count": notify_enabled_count,
        },
        "accounts": {
            "total": len(account_items),
            "active": active_count,
            "inactive": inactive_count,
            "token_missing_302": token_missing_302,
            "items": account_items,
        },
        "sources": {
            "total": sources_total,
            "enabled": sources_enabled,
            "last_scan_at": last_scan_at,
            "last_scan_files": last_scan_files,
        },
        "organize": {
            "tasks": org_tasks_total,
            "last_run": last_org_payload,
        },
        "workflows": {
            "total": wf_total,
            "enabled": wf_enabled,
            "last_run": last_wf_payload,
        },
        "oplogs": {
            "hours": hours,
            "total": oplog_total,
            "success": oplog_success,
            "failed": oplog_failed,
            "failed_new": oplog_failed_new,
            "acked_until_id": acked_until_id,
            "acked_at": ack_state.get("until_at"),
            "recent_failures": recent_failures,
            "by_module": by_module,
        },
        "strm": strm_info,
        "resource_search": {
            "sources": search_sources,
        },
        "storage": {
            "used_bytes": used_bytes,
            "total_bytes": total_bytes,
            "used_ratio": used_ratio,
        },
        "queue": {
            "running_tasks": max(running_org + running_wf, int(hb_snap.get("active_count") or 0)),
            "pending_retry": 0,
            "active_tasks": hb_snap["tasks"],
            "longest_unbeaten_task": hb_snap["longest_unbeaten_task"],
            "writer_holder": hb_snap.get("writer_holder"),
            "background_jobs": background_job_manager.stats(),
            "db": {
                "writer_holder": hb_snap.get("writer_holder"),
            },
        },
    }


@router.get("/overview", dependencies=[Depends(require_permissions(TASK_READ))])
def get_system_overview(
    hours: int = Query(24, ge=1, le=720),
    refresh: bool = Query(False),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """F-068: 聚合系统总览接口（15s 内存缓存，零重网络探活，目标耗时 <300ms）。"""
    if not refresh:
        with _OVERVIEW_LOCK:
            hit = _OVERVIEW_CACHE.get(hours)
        if hit is not None:
            return {**hit, "cached": True}
    payload = _build_overview_payload(db, hours=hours)
    with _OVERVIEW_LOCK:
        _OVERVIEW_CACHE[hours] = payload
    return payload


def _get_retention_status(db: Session) -> dict[str, Any]:
    last_row = (
        db.execute(
            select(OperationLog)
            .where(OperationLog.module == "maintenance", OperationLog.action == "retention_cleanup")
            .order_by(OperationLog.id.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    last_detail = None
    if last_row is not None and last_row.detail_json:
        try:
            last_detail = json.loads(last_row.detail_json)
        except Exception as exc:
            logger.debug("解析上次保留清理 detail 失败: %s", exc)
    return {
        "operation_logs_retention_days": int(settings.operation_logs_retention_days),
        "monitor_file_records_retention_days": int(settings.monitor_file_records_retention_days),
        "playback_records_retention_days": int(settings.playback_records_retention_days),
        "last_run": (
            {
                "at": _iso(last_row.started_at),
                "status": last_row.status,
                "message": last_row.summary or "",
                "detail": last_detail,
            }
            if last_row is not None
            else None
        ),
    }


@router.get("/retention", dependencies=[Depends(require_permissions(TASK_READ))])
def get_system_retention(db: Session = Depends(get_db)) -> dict[str, Any]:
    """T21: 返回运行日志 / 历史文件记录 / 播放记录三项保留期配置与最近一次清理结果。"""
    return _get_retention_status(db)


@router.get("/db-size", dependencies=[Depends(require_permissions(TASK_READ))])
def get_system_db_size(db: Session = Depends(get_db)) -> dict[str, Any]:
    """R2-53 / T21: 返回核心高频增长表的当前行数统计及三项保留策略摘要。"""
    tables = {
        "operation_logs": OperationLog,
        "monitor_file_records": MonitorFileRecord,
        "drive_account_lsdir_cache": DriveAccountLsdirCache,
        "playback_records": PlaybackRecord,
        "tasks": Task,
        "drive_accounts": DriveAccount,
    }
    counts: dict[str, int] = {}
    for name, model in tables.items():
        counts[name] = int(db.execute(select(func.count()).select_from(model)).scalar() or 0)
    return {
        "tables": counts,
        "total_rows": sum(counts.values()),
        "retention": _get_retention_status(db),
    }


def run_retention_cleanup(
    db: Session,
    *,
    operation_logs_retention_days: int | None = None,
    monitor_file_records_retention_days: int | None = None,
    playback_records_retention_days: int | None = None,
    dry_run: bool = False,
    trigger: str = "manual",
) -> dict[str, Any]:
    """R2-53 / T21: 清理过期 operation_logs、非 planned 的 monitor_file_records 与过期 playback_records。"""
    op_days = max(
        1,
        min(
            3650,
            int(
                operation_logs_retention_days
                if operation_logs_retention_days is not None
                else settings.operation_logs_retention_days
            ),
        ),
    )
    mfr_days = max(
        1,
        min(
            3650,
            int(
                monitor_file_records_retention_days
                if monitor_file_records_retention_days is not None
                else settings.monitor_file_records_retention_days
            ),
        ),
    )
    pb_days = max(
        1,
        min(
            3650,
            int(
                playback_records_retention_days
                if playback_records_retention_days is not None
                else settings.playback_records_retention_days
            ),
        ),
    )
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    op_cutoff = now_naive - timedelta(days=op_days)
    mfr_cutoff = now_naive - timedelta(days=mfr_days)
    pb_cutoff = now_naive - timedelta(days=pb_days)

    op_cond = OperationLog.started_at < op_cutoff
    mfr_cond = (MonitorFileRecord.updated_at < mfr_cutoff) & (MonitorFileRecord.status != "planned")
    pb_cond = PlaybackRecord.created_at < pb_cutoff

    op_candidates = int(db.execute(select(func.count()).select_from(OperationLog).where(op_cond)).scalar() or 0)
    mfr_candidates = int(db.execute(select(func.count()).select_from(MonitorFileRecord).where(mfr_cond)).scalar() or 0)
    pb_candidates = int(db.execute(select(func.count()).select_from(PlaybackRecord).where(pb_cond)).scalar() or 0)

    deleted_ops = 0
    deleted_mfr = 0
    deleted_pb = 0
    if not dry_run:
        if op_candidates > 0:
            deleted_ops = int(db.execute(delete(OperationLog).where(op_cond)).rowcount or 0)
        if mfr_candidates > 0:
            deleted_mfr = int(db.execute(delete(MonitorFileRecord).where(mfr_cond)).rowcount or 0)
        if pb_candidates > 0:
            deleted_pb = int(db.execute(delete(PlaybackRecord).where(pb_cond)).rowcount or 0)
        summary_msg = (
            f"清理运行日志 {deleted_ops} 行 / 历史文件记录 {deleted_mfr} 行 / 播放记录 {deleted_pb} 行"
            f"（保留 {op_days} 天 / {mfr_days} 天 / {pb_days} 天）"
        )
        try:
            from app.services import operation_logs as oplog_svc

            oplog_svc.write_operation_log(
                db,
                module="maintenance",
                action="retention_cleanup",
                status="success",
                trigger=trigger,
                target_type="database",
                target_name="retention",
                summary=summary_msg,
                detail={
                    "operation_logs_retention_days": op_days,
                    "monitor_file_records_retention_days": mfr_days,
                    "playback_records_retention_days": pb_days,
                    "deleted_operation_logs": deleted_ops,
                    "deleted_monitor_file_records": deleted_mfr,
                    "deleted_playback_records": deleted_pb,
                    "deleted": {
                        "operation_logs": deleted_ops,
                        "monitor_file_records": deleted_mfr,
                        "playback_records": deleted_pb,
                    },
                },
            )
        except Exception:
            logger.warning("写入 maintenance 清理运行日志失败", exc_info=True)
        db.commit()

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "operation_logs_retention_days": op_days,
        "monitor_file_records_retention_days": mfr_days,
        "playback_records_retention_days": pb_days,
        "would_delete_operation_logs": op_candidates,
        "would_delete_monitor_file_records": mfr_candidates,
        "would_delete_playback_records": pb_candidates,
        "deleted_operation_logs": deleted_ops,
        "deleted_monitor_file_records": deleted_mfr,
        "deleted_playback_records": deleted_pb,
        "deleted": {
            "operation_logs": deleted_ops,
            "monitor_file_records": deleted_mfr,
            "playback_records": deleted_pb,
        },
    }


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
