"""把「监控整理」的监控源注册进站点既有的 TaskSchedulerManager。

设计：
- 不新建 crontab 配置表，直接按每个监控源的 `poll_seconds` 用 IntervalTrigger 注册；
- job id 固定为 `monitor_source_{id}`，由 TaskSchedulerManager.reload() 每次全量重算，
  已删除/已停用/间隔为 0 的源对应 job 会被移除；
- 到点后的动作：先扫描指纹，再按该源下所有启用的整理任务各自跑一次
  （dry-run 任务只出计划，apply 任务才会真动网盘）。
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
    from app.services.monitor_organize import runner, scanner

    with SessionLocal() as db:
        if quota_scheduler.is_scheduler_paused(db):
            logger.info("全局调度已暂停，跳过监控源触发 source_id=%s trigger=%s", source_id, trigger)
            return
        source = db.get(MonitorSource, source_id)
        if source is None or not source.enabled:
            logger.info("监控源已删除或停用，跳过 source_id=%s", source_id)
            return
        try:
            adapter = runner.get_source_adapter(db, source)
            if adapter is None:
                source.last_error = f"取不到适配器（源类型 {getattr(source, 'source_type', 'account')}）：{source.dir_path}"
                db.commit()
                return

            tasks = list(
                db.scalars(
                    select(MonitorOrganizeTask).where(
                        MonitorOrganizeTask.source_id == source_id,
                        MonitorOrganizeTask.enabled.is_(True),
                    )
                ).all()
            )
            if not tasks:
                # 仅在没有启用整理任务时做一次纯目录指纹扫描
                root_fid = None
                if not scanner.is_local_source(source):
                    root_fid = scanner.extract_dir_fid(adapter, source.dir_path)
                    if not root_fid:
                        source.last_error = f"无法访问监控目录：{source.dir_path}"
                        db.commit()
                        return
                outcome = scanner.scan_source(
                    db,
                    source,
                    adapter,
                    root_fid=root_fid,
                    trigger=trigger,
                    dirty_rel_dirs=dirty_rel_dirs,
                )
                db.commit()
                logger.info(
                    "监控源纯扫描完成 source_id=%s trigger=%s strategy=%s 文件=%s 新增=%s 变化=%s 剪枝=%s",
                    source_id,
                    trigger,
                    outcome.strategy_used,
                    outcome.scanned_files,
                    len(outcome.new_files),
                    len(outcome.changed_files),
                    outcome.pruned_dirs,
                )
                return

            for task in tasks:
                if runner.is_task_running(task.id):
                    logger.info("整理任务正在运行中，跳过本次触发 task_id=%s trigger=%s", task.id, trigger)
                    continue
                mode = task.mode if task.mode in ("dry_run", "apply") else "dry_run"
                runner.run_task(
                    db,
                    task,
                    mode=mode,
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

    for job_id, poll_seconds in desired.items():
        source_id = int(job_id[len(JOB_ID_PREFIX):])
        try:
            trigger_kwargs: dict[str, Any] = {"seconds": poll_seconds}
            # R3-2: 仅短间隔（<20s）才推迟 20s 首发，长间隔保持默认 now + poll_seconds 避免开机/reload 惊群
            if poll_seconds < 20:
                trigger_kwargs["start_date"] = datetime.now(timezone.utc) + timedelta(seconds=20)
            scheduler.add_job(
                run_monitor_source,
                trigger=IntervalTrigger(**trigger_kwargs),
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

        invalidate_monitor_source_index()
        local_monitor_watch_manager.sync_watches()
    except Exception as exc:
        logger.debug("监控整理监听器同步跳过: %s", exc)


__all__ = ["JOB_ID_PREFIX", "apply_monitor_organize_jobs", "job_id_for", "run_monitor_source"]
