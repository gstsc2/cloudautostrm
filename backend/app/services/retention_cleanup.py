"""R2-53 / T21: 数据库保留期清理服务（从 api/routes/overview.py 下沉，消除调度器反向导入路由）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.models.monitor_file_record import MonitorFileRecord
from app.models.operation_log import OperationLog
from app.models.playback_record import PlaybackRecord

logger = logging.getLogger(__name__)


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

    agent_uploads_cleaned = 0
    try:
        from app.services.ai_agent.runtime import purge_expired_agent_uploads

        agent_uploads_cleaned = purge_expired_agent_uploads(retention_days=op_days, dry_run=dry_run)
    except Exception as exc:
        logger.debug("purge_expired_agent_uploads skipped: %s", exc)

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
        "deleted_agent_uploads": 0 if dry_run else agent_uploads_cleaned,
        "would_delete_agent_uploads": agent_uploads_cleaned,
        "deleted": {
            "operation_logs": deleted_ops,
            "monitor_file_records": deleted_mfr,
            "playback_records": deleted_pb,
            "agent_uploads": 0 if dry_run else agent_uploads_cleaned,
        },
    }
