"""T20: 内置定时自动备份服务（04:50 错峰运行 / 仅清理 auto 旧备份 / 失败走 backup_failed 通知 / 支持热重载）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
import time
from typing import Any

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.models.operation_log import OperationLog
from app.services import backup_restore, operation_logs, task_heartbeat
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

BACKUP_SCHEDULE_CONFIG_KEY = "backup_schedule"
_AUTO_BACKUP_RE = re.compile(r"^cloudautostrm-backup-[0-9]{8}-[0-9]{6}(?:-[0-9a-f]{6})?-auto\.zip$")


def _strict_bool(value: Any, *, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"backup_schedule.{field} 必须为布尔值（true/false）")
    return value


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


_INCLUDE_SECRETS_EXPLICIT_KEY = "_include_secrets_explicit"


def migrate_legacy_backup_schedule_secrets(db: Session) -> bool:
    """R2-135: 无 schema 一次性收敛旧版默认写入的 backup_schedule.include_secrets=true → false。

    仅处理未标记 `_include_secrets_explicit=true` 的历史记录；用户显式通过 PUT 开启的保留原值但打警告。
    """
    saved = read_config_raw(db, BACKUP_SCHEDULE_CONFIG_KEY)
    if not isinstance(saved, dict):
        return False
    if bool(saved.get("include_secrets")) and not bool(saved.get(_INCLUDE_SECRETS_EXPLICIT_KEY)):
        saved["include_secrets"] = False
        write_config_raw(db, BACKUP_SCHEDULE_CONFIG_KEY, saved)
        logger.warning(
            "R2-135: 历史备份计划仍包含凭据（include_secrets=true），已自动收敛为 false；如确需包含凭据请手动重新开启"
        )
        return True
    return False


def load_backup_schedule_config(db: Session) -> dict[str, Any]:
    """纯读路径（Phase 4-3 C-06/C-07）：严禁在读函数内隐式写库，且严格按 isinstance(..., bool) 解析布尔项。"""
    cfg: dict[str, Any] = {
        "enabled": bool(settings.backup_schedule_enabled),
        "hour": max(0, min(23, int(settings.backup_cron_hour))),
        "minute": max(0, min(59, int(settings.backup_cron_minute))),
        "keep": max(1, min(60, int(settings.backup_keep))),
        "include_secrets": bool(settings.backup_include_secrets),
    }
    saved = read_config_raw(db, BACKUP_SCHEDULE_CONFIG_KEY)
    if isinstance(saved, dict):
        try:
            if "enabled" in saved and isinstance(saved["enabled"], bool):
                cfg["enabled"] = saved["enabled"]
            if "hour" in saved and not isinstance(saved["hour"], bool):
                cfg["hour"] = max(0, min(23, int(saved["hour"])))
            if "minute" in saved and not isinstance(saved["minute"], bool):
                cfg["minute"] = max(0, min(59, int(saved["minute"])))
            if "keep" in saved and not isinstance(saved["keep"], bool):
                cfg["keep"] = max(1, min(60, int(saved["keep"])))
            if "include_secrets" in saved and isinstance(saved["include_secrets"], bool):
                raw_inc = saved["include_secrets"]
                explicit = saved.get(_INCLUDE_SECRETS_EXPLICIT_KEY) is True
                if raw_inc and not explicit:
                    cfg["include_secrets"] = False
                    logger.warning(
                        "R2-135: 历史备份计划未显式授权包含凭据，读取时已收敛为 false（不隐式写库）"
                    )
                else:
                    cfg["include_secrets"] = raw_inc
                    if raw_inc:
                        logger.warning("R2-135: 历史备份任务仍包含凭据（include_secrets=true），建议改为 false")
        except Exception as exc:
            logger.debug("解析 backup_schedule 配置失败，回退默认值: %s", exc)
    return cfg


def save_backup_schedule_config(db: Session, patch: dict[str, Any]) -> dict[str, Any]:
    prev_saved = read_config_raw(db, BACKUP_SCHEDULE_CONFIG_KEY)
    prev_explicit = (prev_saved.get(_INCLUDE_SECRETS_EXPLICIT_KEY) is True) if isinstance(prev_saved, dict) else False

    cfg = load_backup_schedule_config(db)
    for k in ("enabled", "include_secrets"):
        if k in patch and patch[k] is not None:
            cfg[k] = _strict_bool(patch[k], field=k)
    for k, lo, hi in (("hour", 0, 23), ("minute", 0, 59), ("keep", 1, 60)):
        if k in patch and patch[k] is not None:
            if isinstance(patch[k], bool):
                raise ValueError(f"backup_schedule.{k} 必须为整数")
            cfg[k] = max(lo, min(hi, int(patch[k])))

    stored = dict(cfg)
    if "include_secrets" in patch and patch["include_secrets"] is not None:
        stored[_INCLUDE_SECRETS_EXPLICIT_KEY] = True
    elif prev_explicit:
        stored[_INCLUDE_SECRETS_EXPLICIT_KEY] = True

    write_config_raw(db, BACKUP_SCHEDULE_CONFIG_KEY, stored)
    return cfg


def _compute_next_run_at(cfg: dict[str, Any]) -> str | None:
    if not bool(cfg.get("enabled")):
        return None
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        sched = task_scheduler_manager.scheduler
        if sched is not None:
            job = sched.get_job("daily_backup")
            if job is not None and getattr(job, "next_run_time", None) is not None:
                return _iso(job.next_run_time)
    except Exception as exc:
        logger.debug("读取运行中 daily_backup next_run_time 失败: %s", exc)
    try:
        trig = CronTrigger(hour=int(cfg["hour"]), minute=int(cfg["minute"]), timezone="Asia/Shanghai")
        nxt = trig.get_next_fire_time(None, datetime.now(timezone.utc))
        return _iso(nxt)
    except Exception as exc:
        logger.debug("计算下次自动备份时间失败: %s", exc)
        return None


def _get_last_auto_backup_run(db: Session) -> dict[str, Any] | None:
    row = (
        db.execute(
            select(OperationLog)
            .where(OperationLog.module == "backup", OperationLog.action == "auto")
            .order_by(OperationLog.id.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    if row is None:
        return None
    filename = None
    if row.detail_json:
        try:
            d = json.loads(row.detail_json)
            if isinstance(d, dict):
                filename = d.get("filename")
        except Exception as exc:
            logger.debug("解析上次自动备份 detail 失败: %s", exc)
    return {
        "at": _iso(row.started_at),
        "status": row.status,
        "message": row.summary or row.error_message or "",
        "filename": filename or row.target_id,
    }


def get_backup_schedule_status(db: Session) -> dict[str, Any]:
    cfg = load_backup_schedule_config(db)
    return {
        **cfg,
        "timezone": "Asia/Shanghai",
        "next_run_at": _compute_next_run_at(cfg),
        "last_run": _get_last_auto_backup_run(db),
    }


def prune_auto_backups(keep: int) -> list[str]:
    """仅按时间清理 tag=auto 的自动备份（永不删 pre-restore 与手动备份）。"""
    limit = max(1, min(60, int(keep or 7)))
    bdir = backup_restore.backup_dir()
    auto_files = sorted(
        [p for p in bdir.iterdir() if p.is_file() and _AUTO_BACKUP_RE.match(p.name)],
        key=lambda p: p.name,
        reverse=True,
    )
    deleted: list[str] = []
    for old_file in auto_files[limit:]:
        try:
            old_file.unlink()
            deleted.append(old_file.name)
        except Exception as exc:
            logger.warning("清理旧自动备份失败 file=%s err=%s", old_file.name, exc)
    return deleted


def run_scheduled_backup(db: Session, *, trigger: str = "scheduler") -> dict[str, Any]:
    """T20: 执行定时自动备份：登记心跳 → create_backup_snapshot(tag='auto') → 仅清理超额 auto 备份 → 写 oplog → 失败发通知。"""
    cfg = load_backup_schedule_config(db)
    t0 = time.monotonic()
    with task_heartbeat.start_task(
        "scheduler:daily_backup",
        kind="backup",
        module="backup",
        action="auto",
        name="每日自动备份",
        stage="snapshot",
        progress="正在创建自动备份快照",
        timeout_seconds=900.0,
    ) as hb:
        try:
            res = backup_restore.create_backup_snapshot(
                db,
                tag="auto",
                include_secrets=bool(cfg.get("include_secrets", False)),
            )
            hb.beat("prune", progress="正在清理超额历史自动备份", done=1, total=2)
            pruned = prune_auto_backups(int(cfg.get("keep") or 7))
            dur_ms = max(0, int((time.monotonic() - t0) * 1000))
            fname = str(res.get("filename") or "")
            summary = f"自动备份成功：{fname}（清理过期自动备份 {len(pruned)} 份，保留最近 {cfg['keep']} 份）"
            operation_logs.write_operation_log(
                db,
                module="backup",
                action="auto",
                status="success",
                trigger=trigger,
                target_type="backup",
                target_id=fname,
                target_name=fname,
                summary=summary,
                detail={
                    "filename": fname,
                    "size_bytes": res.get("size_bytes"),
                    "include_secrets": bool(cfg.get("include_secrets", False)),
                    "keep": int(cfg["keep"]),
                    "pruned": pruned,
                },
                duration_ms=dur_ms,
            )
            db.commit()
            hb.beat("done", progress=summary, done=2, total=2)
            return {"ok": True, "filename": fname, "pruned": pruned, "message": summary}
        except Exception as exc:
            db.rollback()
            dur_ms = max(0, int((time.monotonic() - t0) * 1000))
            reason = str(exc)[:300]
            summary = f"自动备份失败：{reason}"
            try:
                operation_logs.write_operation_log(
                    None,
                    module="backup",
                    action="auto",
                    status="failed",
                    trigger=trigger,
                    target_type="backup",
                    target_name="auto",
                    summary=summary,
                    error_message=reason,
                    duration_ms=dur_ms,
                )
            except Exception as log_exc:
                logger.debug("写入自动备份失败 oplog 异常: %s", log_exc)
            try:
                from app.services.notifications.sender import send_runtime

                send_runtime(
                    db,
                    "⚠️ 自动备份失败",
                    summary,
                    event_key="backup_failed",
                    ctx={"reason": reason, "task_name": "每日自动备份"},
                )
            except Exception as notify_exc:
                logger.warning("发送 backup_failed 通知失败: %s", notify_exc)
            return {"ok": False, "error": reason, "message": summary}
