"""首页聚合总览、保留期状态与核心表行数统计服务（供 `/api/overview` 等路由调用）。"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import logging
import time
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.core.version import APP_VERSION
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.playback_record import PlaybackRecord
from app.models.strm_sync_state import StrmSyncState
from app.models.task import Task
from app.models.tmdb_setting import TMDBSetting
from app.services import tmdb_settings as tmdb_settings_service
from app.services import webdav_accounts
from app.services.operation_logs import _is_expected_failure_log
from app.services.organize_records_query import count_organize_needs_confirm
from app.services.account_write_coordinator import snapshot_active_writes
from app.services.background_jobs import background_job_manager
from app.services.dl302_settings import (
    DL302_SUPPORTED_DRIVE_TYPES,
    extract_dl302_cache_base_paths,
    get_or_create_dl302_setting,
    inspect_dl302_account_capability,
    load_dl302_config,
)
from app.services.dl302_strm import get_dl302_strm_summary, load_effective_strm_config
from app.services.drive_accounts import (
    list_drive_accounts,
    resolve_drive_account_config,
    serialize_drive_account,
)
from app.services.resource_search import get_last_health_snapshot

logger = logging.getLogger(__name__)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.isoformat()


def _collect_accounts_section(db: Session) -> tuple[list[DriveAccount], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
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
    accounts_section = {
        "total": len(account_items),
        "active": active_count,
        "inactive": inactive_count,
        "token_missing_302": token_missing_302,
        "items": account_items,
    }
    storage_section = {
        "used_bytes": used_bytes,
        "total_bytes": total_bytes,
        "used_ratio": used_ratio,
    }
    return accounts, serialized_accs, accounts_section, storage_section


def _collect_monitor_section(db: Session) -> tuple[dict[str, Any], dict[str, Any], int]:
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
    running_org = int(
        db.execute(
            select(func.count()).select_from(MonitorOrganizeRun).where(MonitorOrganizeRun.status == "running")
        ).scalar()
        or 0
    )
    sources_section = {
        "total": sources_total,
        "enabled": sources_enabled,
        "last_scan_at": last_scan_at,
        "last_scan_files": last_scan_files,
    }
    organize_section = {
        "tasks": org_tasks_total,
        "last_run": last_org_payload,
    }
    return sources_section, organize_section, running_org


def _collect_oplogs_section(db: Session, *, since_naive: datetime, hours: int) -> dict[str, Any]:
    from app.services import ui_ack

    oplog_total = int(
        db.execute(select(func.count()).select_from(OperationLog).where(OperationLog.started_at >= since_naive)).scalar()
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
    ack_state = ui_ack.get_ack_state(db)
    acked_until_id = int(ack_state.get("until_id") or 0)
    # Stream the failure window once, without loading each log's related entries.
    failures = (
        select(OperationLog.id, OperationLog.module, OperationLog.action, OperationLog.detail_json,
               OperationLog.error_message, OperationLog.summary, OperationLog.started_at)
        .where(OperationLog.started_at >= since_naive, OperationLog.status == "failed")
        .order_by(OperationLog.id.desc())
        .execution_options(yield_per=50)
    )
    oplog_failed = 0
    unread: Counter[str] = Counter()
    recent_failures = []
    for row in db.execute(failures):
        if _is_expected_failure_log(row):
            continue
        oplog_failed += 1
        if row.id > acked_until_id:
            unread[row.module or ""] += 1
        if len(recent_failures) < 5:
            recent_failures.append({
                "id": row.id,
                "module": row.module,
                "action": row.action,
                "summary": row.summary or row.error_message or "",
                "started_at": _iso(row.started_at),
            })

    return {
        "hours": hours,
        "total": oplog_total,
        "success": oplog_success,
        "failed": oplog_failed,
        "failed_new": sum(unread.values()),
        "acked_until_id": acked_until_id,
        "acked_at": ack_state.get("until_at"),
        "recent_failures": recent_failures,
        "by_module": [{"module": module, "count": count} for module, count in unread.most_common(10)],
    }


def _collect_onboarding_section(
    db: Session,
    *,
    accounts: list[DriveAccount],
    serialized_accs: list[dict[str, Any]],
    active_count: int,
    strm_summary: dict[str, Any],
) -> dict[str, Any]:
    onboarding_info: dict[str, Any] = {
        "drives_active": active_count,
        "drives_enabled": sum(1 for a in serialized_accs if a.get("enabled")),
        "drives_with_302_path": 0,
        "tmdb_configured": False,
        "strm_enabled": False,
        "strm_files": int(strm_summary.get("generated_file_count") or 0),
        "strm_prefix_configured": False,
        "strm_prefix_loopback": False,
        "media_targets_count": 0,
        "webdav_ready": False,
    }
    try:
        onboarding_info["drives_with_302_path"] = sum(
            1 for a in accounts if bool(getattr(a, "enabled", False)) and bool(extract_dl302_cache_base_paths(a))
        )
        tmdb_row = db.execute(select(TMDBSetting).order_by(TMDBSetting.id.asc()).limit(1)).scalars().first()
        if tmdb_row is not None:
            tmdb_rt = tmdb_settings_service.get_tmdb_runtime_config(tmdb_row)
            onboarding_info["tmdb_configured"] = bool(str(tmdb_rt.get("api_key") or "").strip())
        dl_cfg = load_dl302_config(get_or_create_dl302_setting(db))
        onboarding_info["strm_enabled"] = bool(dl_cfg.get("strm_enabled"))
        prefix_url = str(dl_cfg.get("strm_prefix_url") or "").strip()
        onboarding_info["strm_prefix_configured"] = bool(prefix_url)
        if prefix_url:
            host = (urlsplit(prefix_url).hostname or "").strip().lower()
            onboarding_info["strm_prefix_loopback"] = host in {"127.0.0.1", "localhost", "::1"}
        onboarding_info["media_targets_count"] = int(
            db.execute(
                select(func.count()).select_from(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))
            ).scalar()
            or 0
        )
        wcfg = webdav_accounts.load_webdav_config_model(db)
        onboarding_info["webdav_ready"] = bool(
            wcfg.enabled and any(bool(a.enabled) for a in (wcfg.accounts or []))
        )
    except Exception as ob_exc:
        logger.debug("overview onboarding summary failed: %s", ob_exc)
    return onboarding_info


def collect_overview_db_part(
    db: Session,
    *,
    hours: int = 24,
    process_start_mono: float = 0.0,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Any]:
    from app.services import task_heartbeat

    now_utc = datetime.now(timezone.utc)
    since_naive = (now_utc - timedelta(hours=hours)).replace(tzinfo=None)

    accounts, serialized_accs, accounts_section, storage_section = _collect_accounts_section(db)
    sources_section, organize_section, running_org = _collect_monitor_section(db)
    oplogs_section = _collect_oplogs_section(db, since_naive=since_naive, hours=hours)

    strm_summary: dict[str, Any] = {}
    strm_cfg: dict[str, Any] = {}
    last_sync_dt = None
    try:
        strm_summary = get_dl302_strm_summary(db)
        strm_cfg = load_effective_strm_config(db)
        last_sync_row = (
            db.execute(select(StrmSyncState).order_by(StrmSyncState.updated_at.desc()).limit(1)).scalars().first()
        )
        if last_sync_row is not None:
            last_sync_dt = last_sync_row.last_incremental_at or last_sync_row.last_full_at or last_sync_row.updated_at
    except Exception as exc:
        logger.debug("overview strm db summary failed: %s", exc)

    health_snap = get_last_health_snapshot()
    search_sources = list((health_snap or {}).get("sources") or [])
    hb_snap = task_heartbeat.snapshot_active_tasks()

    notify_configured = False
    notify_enabled_count = 0
    try:
        from app.services.notifications import legacy_notify
        from app.services.notifications.settings import get_or_create_notification_setting, load_notification_config

        n_item = get_or_create_notification_setting(db)
        n_cfg = load_notification_config(n_item)
        notify_enabled_count = len(legacy_notify.list_enabled_channel_ids(n_cfg))
        notify_configured = notify_enabled_count > 0
    except Exception as n_exc:
        logger.debug("overview notifications status failed: %s", n_exc)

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
    onboarding_info = _collect_onboarding_section(
        db,
        accounts=accounts,
        serialized_accs=serialized_accs,
        active_count=int(accounts_section["active"]),
        strm_summary=strm_summary,
    )

    uptime_seconds = int(max(0.0, time.monotonic() - process_start_mono)) if process_start_mono > 0 else 0
    tasks_banned_count = int(
        db.execute(
            select(func.count(Task.id)).where(
                Task.task_type == "drama",
                Task.enabled.is_(True),
                Task.shareurl_ban.is_not(None),
                func.trim(Task.shareurl_ban) != "",
            )
        ).scalar()
        or 0
    )
    organize_needs_confirm_count = count_organize_needs_confirm(db)
    organize_section["needs_confirm_count"] = organize_needs_confirm_count
    payload = {
        "generated_at": now_utc.isoformat(),
        "cached": False,
        "tasks_banned_count": tasks_banned_count,
        "organize_needs_confirm_count": organize_needs_confirm_count,
        "health": {
            "version": APP_VERSION,
            "db_connected": True,
            "uptime_seconds": uptime_seconds,
        },
        "dl2": dl2_info,
        "onboarding": onboarding_info,
        "notifications": {
            "configured": notify_configured,
            "enabled_count": notify_enabled_count,
        },
        "accounts": accounts_section,
        "sources": sources_section,
        "organize": organize_section,
        "oplogs": oplogs_section,
        "strm": {
            "total_files": int(strm_summary.get("generated_file_count") or 0),
            "broken": 0,
            "prefix": str(strm_cfg.get("strm_prefix_url") or "").strip().rstrip("/") or None,
            "mismatch": False,
            "truncated": False,
            "last_sync_at": _iso(last_sync_dt),
        },
        "resource_search": {
            "sources": search_sources,
        },
        "storage": storage_section,
        "queue": {
            "running_tasks": max(running_org, int(hb_snap.get("active_count") or 0)),
            "pending_retry": 0,
            "active_tasks": hb_snap["tasks"],
            "longest_unbeaten_task": hb_snap["longest_unbeaten_task"],
            "writer_holder": hb_snap.get("writer_holder"),
            "active_writes": snapshot_active_writes(),
            "background_jobs": background_job_manager.stats(),
            "db": {
                "writer_holder": hb_snap.get("writer_holder"),
            },
        },
    }
    return payload, strm_summary, strm_cfg, last_sync_dt


def get_retention_status(db: Session) -> dict[str, Any]:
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


def collect_db_table_counts(db: Session) -> dict[str, Any]:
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
        "retention": get_retention_status(db),
    }
