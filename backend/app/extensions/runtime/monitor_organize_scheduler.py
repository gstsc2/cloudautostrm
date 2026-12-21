"""把「监控整理」的监控源注册进站点既有的 TaskSchedulerManager。

设计：
- 不新建 crontab 配置表，直接按每个监控源的 `poll_seconds` 用 IntervalTrigger 注册；
- job id 固定为 `monitor_source_{id}`，由 TaskSchedulerManager.reload() 每次全量重算，
  已删除/已停用/间隔为 0 的源对应 job 会被移除；
- 到点后仅按该源下启用的整理任务各自以 `apply` 真实执行
  （v3.2.0 去运行模式：手动试运行走 `POST /tasks/{id}/plan`，启用态自动调度统一真实落盘，防存量 `mode='dry_run'` 变死任务）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource

logger = logging.getLogger(__name__)

JOB_ID_PREFIX = "monitor_source_"


def job_id_for(source_id: int) -> str:
    return f"{JOB_ID_PREFIX}{int(source_id)}"


def run_monitor_source(
    source_id: int,
    *,
    trigger: str = "schedule",
    dirty_rel_dirs: set[str] | None = None,
) -> None:
    """到点或事件唤醒执行：按源下启用的整理任务执行（避免先全扫一次再由 run_task 二扫击穿 settle_scans）。"""
    from app.services import quota_scheduler
    from app.services.monitor_organize import runner
    from app.services.monitor_organize.execution_boundary import source_scope

    with SessionLocal() as db:
        if quota_scheduler.is_scheduler_paused(db):
            logger.info("全局调度已暂停，跳过监控源触发 source_id=%s trigger=%s", source_id, trigger)
            return
        source = db.get(MonitorSource, source_id)
        if source is None or not source.enabled or source.poll_seconds <= 0:
            logger.info("监控源已删除、停用或仅手动，跳过 source_id=%s", source_id)
            return
        try:
            tasks = list(
                db.scalars(
                    select(MonitorOrganizeTask).where(
                        MonitorOrganizeTask.source_id == source_id,
                        MonitorOrganizeTask.enabled.is_(True),
                    )
                ).all()
            )
            if not tasks:
                return
            scope = source_scope(source)
            adapter = runner.get_source_adapter(db, source)
            if adapter is None:
                source.last_error = f"取不到适配器（源类型 {source.source_type}）：{source.dir_path}"
                db.commit()
                return

            for task in tasks:
                if not source.enabled or source.poll_seconds <= 0 or source_scope(source) != scope:
                    return
                if not task.enabled or task.source_id != source_id:
                    continue
                if runner.is_task_running(task.id, db=db):
                    logger.info("整理任务正在运行中，跳过本次触发 task_id=%s trigger=%s", task.id, trigger)
                    continue
                # v3.2.0: 启用态监控整理任务定时/事件触发统一按 apply 执行（兼容存量 mode='dry_run' 记录不失效）
                runner.run_task(
                    db,
                    task,
                    mode="apply",
                    trigger=trigger,
                    adapter=adapter,
                    dirty_rel_dirs=dirty_rel_dirs,
                )
                db.commit()
        except Exception as exc:  # 定时任务里绝不能抛出去
            logger.exception("监控源执行失败 source_id=%s trigger=%s: %s", source_id, trigger, exc)
            db.rollback()


def apply_monitor_organize_jobs(scheduler: Any) -> None:
    """按监控源全量重算 job（由 TaskSchedulerManager.reload() 调用）。"""
    if scheduler is None:
        return

    from apscheduler.triggers.interval import IntervalTrigger

    desired: dict[str, int] = {}
    with SessionLocal() as db:
        sources = db.scalars(select(MonitorSource)).all()
        for source in sources:
            if not source.enabled:
                continue
            poll_seconds = int(source.poll_seconds or 0)
            if poll_seconds <= 0:
                continue
            desired[job_id_for(source.id)] = poll_seconds

    # 移除不再需要的 job
    for job in scheduler.get_jobs():
        job_id = getattr(job, "id", "")
        if job_id.startswith(JOB_ID_PREFIX) and job_id not in desired:
            scheduler.remove_job(job_id)
            logger.info("已移除监控整理调度 job_id=%s", job_id)

    now = datetime.now(timezone.utc)
    ordered = sorted(desired.items(), key=lambda kv: int(kv[0][len(JOB_ID_PREFIX):]))
    for idx, (job_id, poll_seconds) in enumerate(ordered):
        source_id = int(job_id[len(JOB_ID_PREFIX):])
        try:
            # R3-2: 短间隔至少推迟 20s，长间隔在首个轮询周期后错峰。
            if poll_seconds < 20:
                start_date = now + timedelta(seconds=20 + idx * 3)
            else:
                offset_sec = (idx * 65) % max(poll_seconds, 1)
                start_date = now + timedelta(seconds=poll_seconds + offset_sec)
            scheduler.add_job(
                run_monitor_source,
                trigger=IntervalTrigger(seconds=poll_seconds, start_date=start_date),
                args=[source_id],
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        except Exception as exc:
            logger.error("监控整理调度注册失败 job_id=%s: %s", job_id, exc)

    if desired:
        logger.info("已加载监控整理调度 %s 个监控源：%s", len(desired), ", ".join(sorted(desired)))
    else:
        logger.info("没有启用的监控整理监控源")

    try:
        from app.services.monitor_organize.internal_hook import invalidate_monitor_source_index
        from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

        invalidate_monitor_source_index(cancel_pending=False)
        local_monitor_watch_manager.sync_watches()
    except Exception as exc:
        logger.debug("监控整理监听器同步跳过: %s", exc)


__all__ = ["JOB_ID_PREFIX", "apply_monitor_organize_jobs", "job_id_for", "run_monitor_source"]
