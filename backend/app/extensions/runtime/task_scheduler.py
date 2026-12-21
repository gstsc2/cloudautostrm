from __future__ import annotations

import os
import random
import time
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.core.settings import settings
from app.db.session import SessionLocal, is_lock_error
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.services.notifications.sender import send_runtime, send_runtime_async
from app.core.net_safety import scrub_sensitive_text
from app.services import audit
from app.services.notifications.task_notify import (
    DRAMA_NOTIFY_TITLE,
    build_task_section,
    dispatch_scheduled_drama_summary_notify,
)
from app.services.task_scheduler import get_or_create_task_scheduler_setting
from app.services.drama_share_repair import repair_banned_drama_tasks
from app.services.tmdb_cache import purge_cold_cache, refresh_expired_cache, refresh_linked_tasks
from app.services.tmdb_cache_scheduler import get_or_create_tmdb_cache_scheduler_setting
from app.services.drive_account_probe_scheduler import get_or_create_drive_account_probe_scheduler_setting
from app.services.drive_accounts import is_transient_probe_error, probe_drive_account, sign_in_drive_account
from app.services.drama_linked_pipeline import DramaLinkedBatchItem, run_drama_linked_batch_pipeline
from app.services.sync_execution_cleanup import purge_old_sync_executions
from app.services.sync_execution_recovery import abort_stale_running_sync_executions
from app.services.sync_task_triggers import should_trigger_linked_sync_for_drama_execution
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.monitor_organize_scheduler import apply_monitor_organize_jobs
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.task_executor import TaskExecutor
from app.extensions.runtime.execution_log import ExecutionLog
from app.core.errors import ApiError


logger = logging.getLogger(__name__)

def _extract_execution_log_section_lines(run_log: str, title: str) -> list[str]:
    target = f"==============={str(title or '').strip()}==============="
    lines = [str(line or "") for line in str(run_log or "").splitlines()]
    collected: list[str] = []
    in_section = False
    for raw in lines:
        line = str(raw or "")
        if line.startswith("==============="):
            if line == target:
                in_section = True
                continue
            if in_section:
                break
        if in_section:
            collected.append(line)
    return collected


def _random_sleep(max_seconds: int, label: str) -> float:
    """自动调度随机休眠：随机取 0~max_seconds 秒，打散周期内的固定运行时间点"""
    if settings.environment == "test" or os.environ.get("PYTEST_CURRENT_TEST"):
        return 0.0
    try:
        limit = int(max_seconds or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return 0.0
    seconds = random.uniform(0, limit)
    logger.info("追剧任务调度随机休眠: %s %.1f 秒（上限 %s 秒）", label, seconds, limit)
    time.sleep(seconds)
    return seconds


def _resolve_playback_log_ingest_interval_sec() -> int:
    """v3.0+ Go 原生数据面播放记录经 UDS 上报且官方镜像已退场 Nginx；Go 模式下固定降频至 300s 消噪（兼容 v2.x 升级残留旧 dl302_access.log）。"""
    has_go_dp = bool(os.getenv("DATAPLANE_UDS_ADDR")) or os.path.exists("/usr/local/bin/cloudautostrm-dataplane")
    return 300 if has_go_dp else 10


class TaskSchedulerManager:
    def __init__(self):
        self.scheduler: BackgroundScheduler | None = None

    def _schedule_ledger_cleanup(self, start_at):
        from app.services.routing_v2.ledger_service import purge_expired_ledger_rows
        from app.services.storage_mutation_retirement import run_wave2_recovery
        self.scheduler.add_job(
            run_wave2_recovery, kwargs={"limit": 50}, id="storage_mutation_recovery",
            trigger=IntervalTrigger(minutes=5, jitter=20),
            replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=90,
        )
        self.scheduler.add_job(
            purge_expired_ledger_rows,
            trigger=IntervalTrigger(minutes=5, start_date=start_at, jitter=20),
            id="admission_ledger_retention",
            replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=90,
        )

    def start(self) -> None:
        if settings.environment == "test" or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        if self.scheduler is not None:
            return
        self.scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
        self.scheduler.start()
        self.reload()
        try:
            # R2-70: 错开整点分钟并叠加 0~25s 随机抖动，彻底消除 :00 整点六任务同时撞写锁
            self.scheduler.add_job(
                run_sync_execution_recovery,
                trigger=CronTrigger(minute="3-59/10", timezone="Asia/Shanghai"),
                id="sync_execution_recovery",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
                jitter=20,
            )
            # P2-0 / R3-2 + r18: Go 数据面模式降频至 300s，非 Go/存量 Nginx 日志保 10s
            _ingest_sec = _resolve_playback_log_ingest_interval_sec()
            interval_start_at = datetime.now(timezone.utc) + timedelta(seconds=max(20, min(_ingest_sec, 60)))
            self.scheduler.add_job(
                run_playback_log_ingest,
                trigger=IntervalTrigger(seconds=_ingest_sec, start_date=interval_start_at, jitter=3),
                id="playback_log_ingest",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=min(_ingest_sec, 30),
            )
            self.scheduler.add_job(
                run_subscriptions_auto_sync,
                trigger=CronTrigger(minute="6-59/15", timezone="Asia/Shanghai"),
                id="subscriptions_auto_sync",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=120,
                jitter=25,
            )
            self.scheduler.add_job(
                run_hdhive_daily_checkin,
                trigger=CronTrigger(hour="8", minute="30", timezone="Asia/Shanghai"),
                id="hdhive_daily_checkin",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
                jitter=30,
            )
            # R2-52: 每日 04:17 轻量孤儿 .strm 对账（移入 .trash/ 不硬删）
            self.scheduler.add_job(
                run_daily_strm_reconcile,
                trigger=CronTrigger(hour="4", minute="17", timezone="Asia/Shanghai"),
                id="daily_strm_reconcile",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
                jitter=30,
            )
            # R2-53 / T21: 每日 04:30 运行日志、历史文件记录与播放记录保留期清理（保留 planned 行）
            self.scheduler.add_job(
                run_daily_retention_cleanup,
                trigger=CronTrigger(hour="4", minute="30", timezone="Asia/Shanghai"),
                id="daily_retention_cleanup",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
                jitter=30,
            )
            self._schedule_ledger_cleanup(interval_start_at)
            # T20: 每日 04:50 内置自动备份（错开 04:17 孤儿对账与 04:30 保留清理）
            try:
                from app.services.backup_scheduler import load_backup_schedule_config

                with SessionLocal() as bdb:
                    bcfg = load_backup_schedule_config(bdb)
                self.apply_backup_schedule_job(bcfg)
            except Exception as b_exc:
                logger.warning("内置定时备份任务加载失败: %s", b_exc)
            # v2.9.0 / F-067 / T6: 每 5 分钟错峰（2-59/5）轮询磁力离线任务进度
            self.scheduler.add_job(
                run_offline_download_poll,
                trigger=CronTrigger(minute="2-59/5", timezone="Asia/Shanghai"),
                id="poll_offline_downloads",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=120,
                jitter=20,
            )
            # v2.36.0: 每 30 分钟错峰（11,41）轮询磁力搜索订阅源并自动提交 115 离线
            self.scheduler.add_job(
                run_magnet_subscriptions_poll,
                trigger=CronTrigger(minute="11,41", timezone="Asia/Shanghai"),
                id="poll_magnet_subscriptions",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
                jitter=25,
            )
            # v2.36.3: 每日 08:17（Asia/Shanghai，避开整点）自动执行站点每日签到（聚影 jying.top + HDHive/re0.me）
            self.scheduler.add_job(
                run_daily_site_checkins,
                trigger=CronTrigger(hour="8", minute="17", timezone="Asia/Shanghai"),
                id="site_daily_checkins",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=3600,
                jitter=90,
            )
            # v3.1.0: 按官方内建扩展配置热同步媒体库健康周报（默认关闭，支持界面实时启停）
            from app.services.builtin_extensions import apply_builtin_extension_schedules
            apply_builtin_extension_schedules(self)
            # v2.15.4 / F-071 / T6: 每 5 分钟错峰（4-59/5）检查静默聚合窗口
            self.scheduler.add_job(
                run_flush_quiet_notifications,
                trigger=CronTrigger(minute="4-59/5", timezone="Asia/Shanghai"),
                id="flush_quiet_notifications",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=120,
                jitter=15,
            )
            # v2.52.0 / edge-v1.1: 每 2 分钟错峰巡检启用心跳的边缘网关节点（偶数分 2-59/2 跳过 :00，避免与 04:17/08:17/08:07 奇数分任务三碰）
            self.scheduler.add_job(
                run_edge_nodes_health_check,
                trigger=CronTrigger(minute="2-59/2", timezone="Asia/Shanghai"),
                id="edge_nodes_health_check",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
                jitter=10,
            )
            # v2.41.4: 每日订阅与入库汇总日报（按 notification_templates 配置热加载，默认每晚 21:30）
            try:
                from app.services.notifications.sender import load_notify_templates

                with SessionLocal() as _ndb:
                    _ntpl = load_notify_templates(_ndb)
                self.apply_daily_digest_job(_ntpl)
            except Exception as _dd_err:
                logger.warning("加载每日订阅日报定时任务失败: %s", _dd_err)
            # v2.45.0: CAS 自动化夜间低峰增量补漏任务（默认关闭，按 cas_automation_config 热加载）
            try:
                from app.services.cas_automation import load_cas_automation_config

                with SessionLocal() as _cdb:
                    _ccfg = load_cas_automation_config(_cdb)
                self.apply_cas_auto_schedule_job(_ccfg)
            except Exception as _ca_err:
                logger.warning("加载 CAS 自动化定时补漏任务失败: %s", _ca_err)
            # v2.45.7: 静态大库父目录 mtime 低频轻探针（默认关闭，按 static_library_probe_config 热加载）
            try:
                from app.services.static_library_probe import load_static_library_probe_config

                with SessionLocal() as _pdb:
                    _pcfg = load_static_library_probe_config(_pdb)
                self.apply_static_library_probe_job(_pcfg)
            except Exception as _sp_err:
                logger.warning("加载静态大库父目录轻探针定时任务失败: %s", _sp_err)
            # v2.46.0: 自定义独立定时（schedule）插件热加载
            try:
                self.apply_scheduled_plugin_jobs()
            except Exception as _pl_err:
                logger.warning("加载独立定时插件任务失败: %s", _pl_err)
        except Exception as e:
            logger.error(f"系统内建周期调度加载失败: {e}")
    def shutdown(self) -> None:
        if self.scheduler is None:
            return
        self.scheduler.shutdown(wait=False)
        self.scheduler = None

    def apply_backup_schedule_job(self, cfg: dict[str, Any]) -> None:
        """T20: 热重载每日自动备份任务（启用则按最新 hour/minute 注册，停用则移除）。"""
        if self.scheduler is None:
            return
        job_id = "daily_backup"
        if not bool(cfg.get("enabled", True)):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        hour = max(0, min(23, int(cfg.get("hour", settings.backup_cron_hour))))
        minute = max(0, min(59, int(cfg.get("minute", settings.backup_cron_minute))))
        self.scheduler.add_job(
            run_daily_backup,
            trigger=CronTrigger(hour=hour, minute=minute, timezone="Asia/Shanghai"),
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=1800,
            jitter=60,
        )

    def apply_daily_digest_job(self, tpl_cfg: dict[str, Any]) -> None:
        """v2.41.4: 热重载每日订阅与入库汇总日报任务（默认每晚 21:30 Asia/Shanghai）。"""
        if self.scheduler is None:
            return
        job_id = "daily_subscription_digest"
        if not bool(tpl_cfg.get("daily_digest_enabled", True)):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        raw_time = str(tpl_cfg.get("daily_digest_time") or "21:30").strip()
        hour, minute = 21, 30
        try:
            hh, mm = raw_time.split(":", 1)
            hour = max(0, min(23, int(hh)))
            minute = max(0, min(59, int(mm)))
        except (ValueError, TypeError):
            hour, minute = 21, 30
        self.scheduler.add_job(
            run_daily_subscription_digest,
            trigger=CronTrigger(hour=str(hour), minute=str(minute), timezone="Asia/Shanghai"),
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=1800,
            jitter=25,
        )

    def apply_cas_auto_schedule_job(self, cfg: dict[str, Any]) -> None:
        """v2.45.0: 热重载 CAS 自动化夜间增量补漏定时任务（默认关闭）。"""
        if self.scheduler is None:
            return
        job_id = "cas_auto_reconcile"
        if not (bool(cfg.get("enabled", False)) and bool(cfg.get("schedule_enabled", False))):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        hour = max(0, min(23, int(cfg.get("schedule_hour", 3) or 0)))
        minute = max(0, min(59, int(cfg.get("schedule_minute", 30) or 0)))
        self.scheduler.add_job(
            run_cas_auto_reconcile_job,
            trigger=CronTrigger(hour=str(hour), minute=str(minute), timezone="Asia/Shanghai"),
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=1800,
            jitter=45,
        )

    def apply_static_library_probe_job(self, cfg: dict[str, Any]) -> None:
        """v2.45.7: 热重载静态大库父目录 mtime 低频轻探针定时任务（默认关闭）。"""
        if self.scheduler is None:
            return
        job_id = "static_library_mtime_probe"
        if not bool(cfg.get("enabled", False)):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        from app.services.static_library_probe import run_static_library_mtime_probe_job

        minutes = max(30, min(10080, int(cfg.get("interval_minutes", 360) or 360)))
        self.scheduler.add_job(
            run_static_library_mtime_probe_job,
            trigger=IntervalTrigger(minutes=minutes, jitter=45),
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=1800,
        )

    def apply_scheduled_plugin_jobs(self) -> None:
        """v2.46.0: 热重载所有已启用的独立定时（schedule）自定义插件任务。"""
        if self.scheduler is None:
            return
        from app.services.plugin_triggers import list_scheduled_plugin_jobs

        # 先清理旧的 plugin_schedule:* 任务
        for existing_job in list(self.scheduler.get_jobs()):
            if str(existing_job.id or "").startswith("plugin_schedule:"):
                self.scheduler.remove_job(existing_job.id)
        try:
            with SessionLocal() as pdb:
                jobs = list_scheduled_plugin_jobs(pdb)
        except Exception as exc:
            logger.warning("查询独立定时插件列表失败: %s", exc)
            return
        for item in jobs:
            pkey = str(item["plugin_key"])
            cron_expr = str(item["cron"])
            job_id = f"plugin_schedule:{pkey}"
            try:
                trig = CronTrigger.from_crontab(cron_expr, timezone="Asia/Shanghai")
                self.scheduler.add_job(
                    run_scheduled_plugin_job,
                    trigger=trig,
                    args=[pkey],
                    id=job_id,
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=300,
                    jitter=15,
                )
            except Exception as exc:
                logger.warning("注册独立定时插件失败 key=%s cron=%s err=%s", pkey, cron_expr, exc)

    def reload(self) -> None:
        if self.scheduler is None:
            return
        with SessionLocal() as db:
            try:
                setting = get_or_create_task_scheduler_setting(db)
                db.commit()
                db.refresh(setting)
                self._apply_setting(setting)
            except OperationalError as e:
                logger.error(f"任务调度配置加载失败: {e}")
                return
            except Exception as e:
                logger.error(f"任务调度配置应用失败: {e}")

            try:
                tmdb_cache_setting = get_or_create_tmdb_cache_scheduler_setting(db)
                db.commit()
                db.refresh(tmdb_cache_setting)
                self._apply_tmdb_cache_setting(tmdb_cache_setting)
            except OperationalError as e:
                logger.error(f"TMDB 缓存调度配置加载失败: {e}")
                return
            except Exception as e:
                logger.error(f"TMDB 缓存调度配置应用失败: {e}")

            try:
                drive_probe_setting = get_or_create_drive_account_probe_scheduler_setting(db)
                db.commit()
                db.refresh(drive_probe_setting)
                self._apply_drive_account_probe_setting(drive_probe_setting)
            except OperationalError as e:
                logger.error(f"驱动账号探测调度配置加载失败: {e}")
                return
            except Exception as e:
                logger.error(f"驱动账号探测调度配置应用失败: {e}")

            # 监控整理：按每个监控源的 poll_seconds 注册/回收 job（不依赖单独的配置表）
            try:
                apply_monitor_organize_jobs(self.scheduler)
            except Exception as e:
                logger.warning("监控整理调度重载失败: %s", e)
            # v2.48.0: 115 生活事件秒级增量轮询守护 Job（仅对开启 life_delta_enabled 的 115 账号生效）
            try:
                self._apply_115_life_delta_job()
            except Exception as e:
                logger.warning("115 生活事件增量调度注册失败: %s", e)
            # v2.46.0: 自定义独立定时（schedule）插件热重载
            try:
                self.apply_scheduled_plugin_jobs()
            except Exception as e:
                logger.warning("独立定时插件调度重载失败: %s", e)
        try:
            from app.services.workflow_engine import sync_workflow_cron_jobs
            sync_workflow_cron_jobs(self.scheduler)
        except Exception as exc:
            logger.warning("工作流调度重载失败: %s", type(exc).__name__)

    def _apply_115_life_delta_job(self) -> None:
        if self.scheduler is None:
            return
        from apscheduler.triggers.interval import IntervalTrigger
        from app.services.life_115_daemon import poll_delta_if_enabled
        from app.services._parts_a3a.listeners import refresh

        self.scheduler.add_job(refresh, trigger=IntervalTrigger(minutes=5), id="listener_refresh",
                               replace_existing=True, max_instances=1, coalesce=True)
        self.scheduler.add_job(
            poll_delta_if_enabled,
            trigger=IntervalTrigger(minutes=2, jitter=20),
            id="life_delta_115_poll",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )

    def _apply_setting(self, setting: Any) -> None:
        if self.scheduler is None:
            return
        job_id = "drama_tasks"
        if not bool(setting.enabled):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        try:
            trigger = CronTrigger.from_crontab(str(setting.crontab), timezone=str(setting.timezone or "Asia/Shanghai"))
            self.scheduler.add_job(
                run_drama_tasks,
                trigger=trigger,
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
                jitter=30,
            )
        except Exception as e:
            logger.error(f"任务调度 crontab 无效 job_id={job_id} crontab={getattr(setting, 'crontab', '')}: {e}")
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return

    def _apply_tmdb_cache_setting(self, setting: Any) -> None:
        if self.scheduler is None:
            return
        job_id = "tmdb_cache_refresh"
        if not bool(getattr(setting, "enabled", False)):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                logger.info("已移除 TMDB 缓存定时刷新调度")
            return
        try:
            trigger = CronTrigger.from_crontab(str(setting.crontab), timezone=str(setting.timezone or "Asia/Shanghai"))
            self.scheduler.add_job(
                run_tmdb_cache_refresh,
                trigger=trigger,
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
                jitter=30,
            )
        except Exception as e:
            logger.error(f"TMDB 缓存调度 crontab 无效 job_id={job_id} crontab={getattr(setting, 'crontab', '')}: {e}")
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        job = self.scheduler.get_job(job_id)
        logger.info(
            "已加载 TMDB 缓存定时刷新调度 only_refresh_linked_tasks=%s max_items_per_run=%s crontab=%s timezone=%s next_run=%s",
            bool(getattr(setting, "only_refresh_linked_tasks", True)),
            int(getattr(setting, "max_items_per_run", 200) or 200),
            str(getattr(setting, "crontab", "")),
            str(getattr(setting, "timezone", "")),
            getattr(job, "next_run_time", None),
        )


    def _apply_drive_account_probe_setting(self, setting: Any) -> None:
        if self.scheduler is None:
            return
        job_id = "drive_account_probe"
        if not bool(getattr(setting, "enabled", False)):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                logger.info("已移除驱动账号探测调度")
            return
        try:
            trigger = CronTrigger.from_crontab(str(setting.crontab), timezone=str(setting.timezone or "Asia/Shanghai"))
            self.scheduler.add_job(
                run_drive_account_probe,
                trigger=trigger,
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
                jitter=30,
            )
        except Exception as e:
            logger.error(f"驱动账号探测调度 crontab 无效 job_id={job_id} crontab={getattr(setting, 'crontab', '')}: {e}")
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        job = self.scheduler.get_job(job_id)
        logger.info(
            "已加载驱动账号探测调度 enabled_only=%s crontab=%s timezone=%s next_run=%s",
            bool(getattr(setting, "enabled_only", True)),
            str(getattr(setting, "crontab", "")),
            str(getattr(setting, "timezone", "")),
            getattr(job, "next_run_time", None),
        )


def _skip_if_scheduler_paused(job_label: str) -> bool:
    """v2.57.1: 统一检查全局调度暂停开关（仅拦截后台自动定时任务，不影响 302 播放与手动点击执行）。"""
    try:
        from app.services.quota_scheduler import is_scheduler_paused

        with SessionLocal() as _db:
            if is_scheduler_paused(_db):
                logger.info("全局调度已暂停，跳过定时任务：%s", job_label)
                return True
    except Exception as exc:
        logger.debug("check scheduler pause for %s failed: %s", job_label, exc)
    return False


def run_drama_tasks() -> None:
    if _skip_if_scheduler_paused("追剧任务定时批处理"):
        return
    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        "scheduler:run_drama_tasks",
        kind="scheduler",
        module="scheduler",
        action="run_drama_tasks",
        name="追剧任务定时批处理",
        stage="random_delay",
        timeout_seconds=1800.0,
    ) as hb:
        # 整批开始前随机延迟，避免每个调度周期都在同一时间点运行
        _random_sleep(settings.drama_schedule_random_delay_max_seconds, "整批延迟")
        hb.beat("running_tasks")
        _run_drama_tasks_body()


def _should_handoff_scheduled_drama_notify(task: Any, execution: Any, q_wait_cnt: int) -> bool:
    if str(getattr(execution, "status", "") or "").lower() != "success" or q_wait_cnt > 0:
        return False
    from app.services.task_stream_runner import execution_handoff

    with SessionLocal() as odb:
        return execution_handoff(odb, task, execution, "notify")


def _run_drama_tasks_body() -> None:
    from app.services.drama_writer_scope import scheduled_execution
    task_ids = []
    task_payloads: list[dict[str, Any]] = []
    with SessionLocal() as db:
        try:
            from app.extensions.runtime.plugin_loader import sync_plugin_definitions

            sync_plugin_definitions(db)
            db.commit()
        except Exception:
            db.rollback()
        rows = db.execute(select(Task.id, Task.task_uid, Task.account_name, Task.shareurl, Task.updated_at)
                          .where(Task.enabled.is_(True), Task.task_type == "drama").order_by(Task.id))
        for tid, uid, account_name, shareurl, version in rows:
            if tid is None:
                continue
            task_ids.append((int(tid), uid, version))
            task_payloads.append({"task_uid": uid, "account_name": account_name, "shareurl": shareurl})

    account_manager = None
    if task_payloads:
        try:
            with SessionLocal() as adb:
                account_manager = DatabaseAccountManager(adb)
            if account_manager is not None:
                account_manager.init_for_tasks(task_payloads)
        except Exception:
            account_manager = None

    sections: list[str] = []
    scheduled_entries: list[tuple[Task, Any, str]] = []
    waiting_quality_tasks: list[tuple[int, str]] = []
    linked_candidates: list[DramaLinkedBatchItem] = []
    auto_delete_candidates: list[tuple[int, Any]] = []

    for index, (task_id, uid, version) in enumerate(task_ids):
        if index > 0:
            # 任务之间随机间隔，避免连续请求过于密集
            _random_sleep(settings.drama_schedule_task_interval_max_seconds, "任务间隔")
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                with SessionLocal() as db:
                    task = db.get(Task, int(task_id))
                if (task is None or not task.enabled or task.task_type != "drama"
                        or task.task_uid != uid or task.updated_at != version):
                    break
                from app.extensions.runtime.drama_orchestrator import DramaRunOrchestrator
                with scheduled_execution(task):
                    execution = DramaRunOrchestrator.run_task_unified(
                        None, task, entrypoint="scheduled_run", account_manager=account_manager,
                        init_account_for_task=False, defer_plugins=False, allow_drama_plugins=True,
                        keep_runtime_tree=True, repair_banned_after=False, audit_source=audit.SOURCE_SCHEDULER)
                try:
                    auto_update_lines = _extract_execution_log_section_lines(str(getattr(execution, "run_log", "") or ""), "自动换链")
                    if auto_update_lines:
                        logger.info("追剧任务调度阶段: 自动换链 task_id=%s task_uid=%s", int(getattr(task, "id", 0) or 0), str(getattr(task, "task_uid", "") or "").strip())
                        for line in auto_update_lines:
                            if str(line or "").strip():
                                logger.info("追剧自动换链: %s", line)
                except Exception as auto_exc:
                    logger.debug("追剧自动换链日志输出忽略: %s", auto_exc)
                should_notify = False
                try:
                    section, should_notify = build_task_section(task, execution)
                    q_wait_cnt = int(getattr(execution, "_quality_waiting_count", 0) or 0)
                    if should_notify and _should_handoff_scheduled_drama_notify(task, execution, q_wait_cnt):
                        should_notify = False
                    if should_notify and section:
                        sections.append(section)
                        scheduled_entries.append((task, execution, section))
                    if q_wait_cnt > 0 and int(getattr(task, "id", 0) or 0) > 0:
                        waiting_quality_tasks.append((int(task.id), str(getattr(task, "taskname", "") or f"任务#{task.id}")))
                except Exception as sec_exc:
                    logger.debug("构建追剧通知分段略过: %s", sec_exc)
                try:
                    if should_trigger_linked_sync_for_drama_execution(execution):
                        from app.services.task_stream_runner import _extract_linked_context

                        tid_val = int(getattr(task, "id", 0) or 0)
                        uid = str(getattr(task, "task_uid", "") or "").strip() or (f"task-{tid_val}" if tid_val > 0 else "")
                        _, found_id, savepath, changed_dirs = _extract_linked_context(
                            task, execution, session_factory=SessionLocal,
                        )
                        normalized_changed_dirs = [
                            str(item or "").strip() for item in (changed_dirs or []) if str(item or "").strip()
                        ]
                        account_id = int(found_id or 0)
                        if uid and account_id > 0 and savepath:
                            linked_candidates.append(
                                DramaLinkedBatchItem(
                                    task_uid=uid,
                                    task_id=int(getattr(task, "id", 0) or 0) or None,
                                    account_id=account_id,
                                    savepath=savepath,
                                    changed_relative_dirs=normalized_changed_dirs or None,
                                )
                            )
                except Exception as link_exc:
                    logger.debug("收集追剧联动同步候选略过: %s", link_exc)
                if str(getattr(execution, "status", "") or "").lower() == "success":
                    auto_delete_candidates.append((int(getattr(task, "id", 0) or 0), execution))
                break
            except OperationalError as exc:
                if attempt < max_attempts and is_lock_error(exc):
                    time.sleep(0.2 * attempt)
                    continue
                logger.warning("追剧任务调度执行异常 task_id=%s err=%s", task_id, scrub_sensitive_text(str(exc)))
                break
            except Exception as exc:
                logger.warning("追剧任务调度执行失败 task_id=%s err=%s", task_id, scrub_sensitive_text(str(exc)))
                break

    if sections:
        dispatch_scheduled_drama_summary_notify(scheduled_entries, sections, waiting_quality_tasks)
    with SessionLocal() as db:
        try:
            logger.info("追剧任务调度阶段: 封禁修复")
            repair_result = repair_banned_drama_tasks(db)
            db.commit()
            logger.info(
                "追剧封禁修复: checked=%s repaired=%s",
                int((repair_result or {}).get("checked") or 0),
                int((repair_result or {}).get("repaired") or 0),
            )
        except Exception:
            db.rollback()
    if linked_candidates:
        logger.info("追剧任务调度联动后置阶段: 候选任务数=%d", len(linked_candidates))
        elog = ExecutionLog(emit_line=lambda s: logger.info("追剧联动后置: %s", s))
        try:
            run_drama_linked_batch_pipeline(
                items=linked_candidates,
                source="scheduler.run_drama_tasks",
                log=elog,
            )
        except Exception as exc:
            logger.exception("追剧联动后置阶段异常 err=%s", str(exc).strip() or type(exc).__name__)

    # 订阅完成后按任务开关自动删除追剧任务（必须在联动同步全部跑完后执行，不删网盘文件）
    if auto_delete_candidates:
        try:
            from app.services.drama_update_progress import maybe_auto_delete_completed_drama_task

            with SessionLocal() as ddb:
                deleted_cnt = 0
                for cand_tid, cand_exec in auto_delete_candidates:
                    if cand_tid <= 0:
                        continue
                    try:
                        deleted_ok, del_reason = maybe_auto_delete_completed_drama_task(
                            ddb,
                            cand_tid,
                            execution=cand_exec,
                            trigger="scheduler",
                        )
                        if deleted_ok:
                            deleted_cnt += 1
                        elif del_reason:
                            logger.info("追剧调度保留任务 task_id=%s 原因=%s", cand_tid, del_reason)
                    except Exception as del_item_exc:
                        logger.warning("追剧完结自动删除单项失败 task_id=%s err=%s", cand_tid, del_item_exc)
                if deleted_cnt > 0:
                    ddb.commit()
                    logger.info("追剧任务调度阶段: 已自动删除订阅完成任务数=%d", deleted_cnt)
        except Exception as del_exc:
            logger.warning("追剧完结自动删除批处理异常: %s", del_exc)


def run_sync_execution_recovery() -> None:
    with SessionLocal() as db:
        try:
            n = abort_stale_running_sync_executions(db, threshold_seconds=2 * 60 * 60)
            cleanup = purge_old_sync_executions(db, keep_per_task=1)
            purged_media_logs = 0
            purged_extra = 0
            try:
                from app.services.media_post.refresh import purge_all_logs as purge_media_refresh_logs

                purged_media_logs = purge_media_refresh_logs(db, keep=50)
            except Exception as media_err:
                logger.debug("清理媒体库刷新日志跳过: %s", media_err)
            try:
                from app.services.drive_token_lock import purge_expired_locks
                from app.services.playback_records import purge_old_records
                from app.services.tmdb_search_cache import purge_expired_search_cache

                purged_extra += int(purge_expired_locks(db) or 0)
                purged_extra += int(purge_expired_search_cache(db) or 0)
                purged_extra += int(purge_old_records(db, retention_days=30) or 0)
            except Exception as extra_err:
                logger.debug("清理缓存/令牌锁/播放记录跳过: %s", extra_err)
            if n or int(cleanup.get("deleted_executions") or 0) or int(cleanup.get("deleted_files") or 0) or purged_media_logs or purged_extra:
                db.commit()
                if cleanup.get("deleted_executions") or cleanup.get("deleted_files"):
                    logger.info(
                        "同步执行历史清理完成 sync_tasks=%s deleted_executions=%s deleted_files=%s",
                        int(cleanup.get("sync_tasks") or 0),
                        int(cleanup.get("deleted_executions") or 0),
                        int(cleanup.get("deleted_files") or 0),
                    )
            else:
                db.rollback()
        except OperationalError as e:
            logger.error(f"同步执行兜底调度失败: {e}")
            db.rollback()
        except Exception as e:
            logger.error(f"同步执行兜底调度异常: {e}")
            db.rollback()


def run_tmdb_cache_refresh() -> None:
    if _skip_if_scheduler_paused("TMDB 缓存定时刷新"):
        return
    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        "scheduler:run_tmdb_cache_refresh",
        kind="scheduler",
        module="tmdb_cache",
        action="refresh",
        name="TMDB 缓存定时刷新",
        stage="refresh",
        timeout_seconds=600.0,
    ):
        with SessionLocal() as db:
            setting = get_or_create_tmdb_cache_scheduler_setting(db)
            db.commit()
            db.refresh(setting)

            max_items = int(getattr(setting, "max_items_per_run", 200) or 200)
            only_linked = bool(getattr(setting, "only_refresh_linked_tasks", True))
            retention_days = int(getattr(setting, "retention_days", 60) or 60)

            try:
                if only_linked:
                    result = refresh_linked_tasks(db, enabled_only=True, max_items=max_items, force=True)
                else:
                    result = refresh_expired_cache(db, max_items=max_items, force=True)
                deleted = purge_cold_cache(db, retention_days=retention_days)
                db.commit()
                logger.info(
                    "TMDB 缓存定时刷新执行完成 only_refresh_linked_tasks=%s max_items_per_run=%s refreshed=%s targets=%s configured=%s purged=%s",
                    only_linked,
                    max_items,
                    int(result.get("refreshed") or 0),
                    int(result.get("targets") or 0),
                    int(result.get("configured") or 0),
                    int(deleted),
                )
            except Exception as e:
                db.rollback()
                logger.warning(
                    "TMDB 缓存定时刷新执行失败 only_refresh_linked_tasks=%s max_items_per_run=%s retention_days=%s err=%s",
                    only_linked,
                    max_items,
                    retention_days,
                    str(e),
                )


def run_drive_account_probe() -> None:
    if _skip_if_scheduler_paused("网盘账号定时探活"):
        return
    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        "scheduler:run_drive_account_probe",
        kind="scheduler",
        module="drive_probe",
        action="probe_all",
        name="网盘账号定时探活",
        stage="probing",
        progress="开始检查网盘账号登录态...",
        timeout_seconds=300.0,
    ) as hb_probe:
        _run_drive_account_probe_body(hb_probe)


def _run_drive_account_probe_body(hb_probe: Any = None) -> None:
    from app.services.quota_scheduler import background_slot, BudgetBusy

    def _is_sqlite_locked(exc: Exception) -> bool:
        if not isinstance(exc, OperationalError):
            return False
        return is_lock_error(exc)

    with SessionLocal() as db:
        setting = get_or_create_drive_account_probe_scheduler_setting(db)
        db.commit()
        db.refresh(setting)
        enabled_only = bool(getattr(setting, "enabled_only", True))
        sign_in_enabled = bool(getattr(setting, "sign_in_enabled", False))
        accounts = (
            db.execute(select(DriveAccount).order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc()))
            .scalars()
            .all()
        )
        account_ids = []
        account_drive_types: dict[int, str] = {}
        skipped = 0
        for account in accounts:
            if enabled_only and not bool(getattr(account, "enabled", False)):
                skipped += 1
                continue
            account_id = int(getattr(account, "id", 0) or 0)
            if account_id > 0:
                account_ids.append(account_id)
                account_drive_types[account_id] = str(getattr(account, "drive_type", "") or "").strip().lower()

    logger.info(
        "开始执行驱动账号自动探测 enabled_only=%s sign_in_enabled=%s accounts=%s",
        enabled_only,
        sign_in_enabled,
        len(account_ids) + skipped,
    )
    ok = 0
    failed = 0

    for idx_acc, account_id in enumerate(account_ids, start=1):
        if hb_probe is not None:
            hb_probe.beat(
                stage="probing",
                progress=f"探活账号 {idx_acc}/{len(account_ids)} (#{account_id})",
                done=idx_acc - 1,
                total=len(account_ids),
            )
        probed_status: str | None = None
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                with SessionLocal() as rdb:
                    account = rdb.get(DriveAccount, account_id)
                    prev_status = getattr(account, "runtime_status", None) if account is not None else None
                    prev_enabled = bool(getattr(account, "enabled", True)) if account is not None else True
                with background_slot("probe"), SessionLocal() as db:
                    probed = probe_drive_account(db, account_id)
                    new_status = getattr(probed, "runtime_status", None)
                    new_enabled = bool(getattr(probed, "enabled", True))
                    from .probe_notice import build_probe_notice
                    notify_content = build_probe_notice(probed, account_id, prev_status, prev_enabled)
                    if notify_content:
                        db.commit()
                        send_runtime_async(
                            DRAMA_NOTIFY_TITLE,
                            notify_content,
                            event_key="drive_account_error",
                            ctx={"account": scrub_sensitive_text(str(getattr(probed, "name", "") or "")), "status": str(new_status or ""), "reason": notify_content},
                            job_name=f"账号探测告警:{account_id}",
                        )
                    probed_status = str(new_status or "").strip() or None
                    ok += 1
                    break
            except BudgetBusy:
                skipped += 1
                break
            except OperationalError as exc:
                if attempt < max_attempts and _is_sqlite_locked(exc):
                    time.sleep(0.2 * attempt)
                    continue
                logger.warning("驱动账号自动探测异常 account_id=%s err=%s", account_id, scrub_sensitive_text(str(exc)))
                failed += 1
                break
            except Exception as exc:
                try:
                    with SessionLocal() as db:
                        account = db.get(DriveAccount, account_id)
                        prev_status = getattr(account, "runtime_status", None) if account is not None else None
                        prev_enabled = bool(getattr(account, "enabled", True)) if account is not None else True
                        if account is not None:
                            # 网络/服务端抖动不降级状态，否则一次探测异常就使账号在各选号链路不可用，
                            # 绕过了 probe 里「累计多次才禁用」的阈值语义
                            transient = is_transient_probe_error(exc)
                            if not transient:
                                account.runtime_status = "inactive"
                            account.last_error = (
                                f"网络或接口暂时异常（未降级状态）：{scrub_sensitive_text(str(exc))}" if transient else scrub_sensitive_text(str(exc))
                            )
                            db.commit()
                            if not transient and (prev_enabled or prev_status == "active"):
                                lines = [
                                    "网盘账号状态异常",
                                    "触发: 自动探测",
                                    f"账号: {getattr(account, 'name', '')} (id={account_id})",
                                    f"类型: {getattr(account, 'drive_type', '')}",
                                    f"状态: {prev_status or '-'} -> inactive",
                                    f"启用: {prev_enabled} -> {bool(getattr(account, 'enabled', True))}",
                                    f"错误: {scrub_sensitive_text(str(exc))}",
                                ]
                                send_runtime_async(
                                    DRAMA_NOTIFY_TITLE,
                                    scrub_sensitive_text("\n".join(lines)),
                                    event_key="drive_account_error",
                                    ctx={"account": scrub_sensitive_text(str(getattr(account, "name", "") or "")), "status": "inactive", "reason": scrub_sensitive_text(str(exc))},
                                    job_name=f"账号探测失败:{account_id}",
                                )
                except Exception:
                    logger.warning("驱动账号自动探测失败后的状态回写异常 account_id=%s", account_id)
                logger.warning("驱动账号自动探测失败 account_id=%s err=%s", account_id, scrub_sensitive_text(str(exc)))
                failed += 1
                break

        if probed_status != "active":
            continue
        if not sign_in_enabled:
            continue
        drive_type = account_drive_types.get(account_id, "")
        if not AdapterFactory.supports_sign_in(drive_type):
            continue

        max_signin_attempts = 3
        for attempt in range(1, max_signin_attempts + 1):
            try:
                with background_slot("probe"), SessionLocal() as sdb:
                    sign_in_drive_account(sdb, account_id, trigger="scheduler")
                    sdb.commit()
                    break
            except BudgetBusy:
                skipped += 1
                break
            except ApiError as exc:
                if exc.code in {"DRIVE_SIGNIN_UNSUPPORTED"}:
                    logger.info("驱动账号自动签到不支持 account_id=%s", account_id)
                else:
                    logger.warning(
                        "驱动账号自动签到失败 account_id=%s code=%s msg=%s",
                        account_id,
                        exc.code,
                        scrub_sensitive_text(exc.message),
                    )
                break
            except OperationalError as exc:
                if attempt < max_signin_attempts and _is_sqlite_locked(exc):
                    time.sleep(0.2 * attempt)
                    continue
                logger.warning("驱动账号自动签到异常 account_id=%s err=%s", account_id, scrub_sensitive_text(str(exc)))
                break
            except Exception as exc:
                logger.warning("驱动账号自动签到异常 account_id=%s err=%s", account_id, scrub_sensitive_text(str(exc)))
                break

    logger.info("驱动账号自动探测完成 ok=%s skipped=%s failed=%s", ok, skipped, failed)


def run_playback_log_ingest() -> None:
    """每分钟增量采集 302/nginx 访问日志写入 playback_records。"""
    from app.services.playback_collector import (
        ingest_playback_log_file,
        reset_ingest_stat_cache_for_tests,
        should_skip_playback_log_ingest,
    )

    if should_skip_playback_log_ingest():
        return
    with SessionLocal() as db:
        try:
            res = ingest_playback_log_file(db)
            if int(res.get("ingested") or 0) > 0:
                db.commit()
                logger.info("302 播放日志增量采集完成 ingested=%s", res.get("ingested"))
            else:
                db.rollback()
        except Exception as exc:
            db.rollback()
            reset_ingest_stat_cache_for_tests()
            logger.debug("302 播放日志增量采集跳过: %s", exc)


def run_subscriptions_auto_sync() -> None:
    """定时检查到期的豆瓣 / 关键词 / RSS / TMDB 订阅及任务级自动搜源。"""
    if _skip_if_scheduler_paused("订阅源定时同步"):
        return
    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        "scheduler:run_subscriptions_auto_sync",
        kind="scheduler",
        module="subscription",
        action="auto_sync",
        name="订阅源定时同步",
        stage="douban",
        timeout_seconds=600.0,
    ) as hb:
        from app.services import extended_subscriptions, subscriptions

        for label, sync in (
            ("豆瓣订阅", subscriptions.run_due_douban_subscriptions),
            ("关键词订阅", extended_subscriptions.run_due_keyword_subscriptions),
            ("RSS 订阅", extended_subscriptions.run_due_rss_subscriptions),
            ("TMDB 订阅", extended_subscriptions.run_due_tmdb_subscriptions),
        ):
            hb.beat(sync.__name__)
            try:
                res = sync(None)
                if res.get("checked"):
                    logger.info("%s定时同步完成 %s", label, res)
            except Exception as exc:
                logger.warning("%s定时同步失败: %s", label, exc)

        hb.beat("drama_auto_search")
        try:
            from app.services.drama_share_autoupdate import run_auto_search_drama_tasks

            res = run_auto_search_drama_tasks()
            if res["checked"]:
                logger.info("追剧任务自动搜源定时完成 %s", res)
        except Exception as exc:
            logger.warning("追剧任务自动搜源定时失败: %s", exc)

        hb.beat("drama_gap_fill")
        from app.services.drama_gap_fill_runtime import run_scheduled_gap_fill_safe
        run_scheduled_gap_fill_safe()


def run_hdhive_daily_checkin() -> None:
    """每日定时为开启自动签到的 HDHive 账号执行签到。"""
    if _skip_if_scheduler_paused("HDHive 每日签到"):
        return
    _run_checkins(sites=False)


def _run_checkins(*, sites: bool) -> None:
    from app.services._parts_a3a.checkins import run_checkins
    from app.services.builtin_extensions import is_builtin_module_enabled

    try:
        with SessionLocal() as db:
            if not is_builtin_module_enabled(db, "site_checkin"):
                return
        logger.info("每日自动签到完成 %s", run_checkins(SessionLocal, sites=sites))
    except Exception as exc:
        logger.warning("每日自动签到失败: %s", type(exc).__name__)


def run_daily_strm_reconcile() -> None:
    """R2-52: 每日 04:17 轻量孤儿 .strm 对账，孤儿移入 .trash/ 不硬删。"""
    if _skip_if_scheduler_paused("每日 STRM 孤儿对账"):
        return
    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        "scheduler:run_daily_strm_reconcile",
        kind="scheduler",
        module="dl302_strm",
        action="reconcile",
        name="每日 STRM 孤儿对账",
        stage="reconciling",
        progress="正在对账本地 .strm 与云盘缓存...",
        timeout_seconds=600.0,
    ):
        with SessionLocal() as db:
            try:
                from app.services.dl302_strm import reconcile_orphan_strm_files

                db.info["reconcile_scope"] = True
                res = reconcile_orphan_strm_files(db, dry_run=False, trigger="scheduler")
                db.commit()
                if res.get("reason") == "memory_guard":
                    return
                logger.info(
                    "每日 STRM 孤儿对账完成 orphans=%s trashed=%s",
                    res.get("orphan_count"),
                    res.get("trashed_count"),
                )
            except Exception as exc:
                db.rollback()
                logger.warning("每日 STRM 孤儿对账失败: %s", exc)


def run_daily_retention_cleanup() -> None:
    """R2-53 / T21: 每日 04:30 按配置保留天数清理过期运行日志、历史整理文件记录与播放记录（保留 planned）。"""
    from app.db.session import session_scope
    from app.services.retention_cleanup import run_retention_cleanup
    if _skip_if_scheduler_paused("每日保留期清理"):
        return
    with session_scope(auto_commit=False) as db:
        try:
            res = run_retention_cleanup(
                db,
                operation_logs_retention_days=int(settings.operation_logs_retention_days),
                monitor_file_records_retention_days=int(settings.monitor_file_records_retention_days),
                playback_records_retention_days=int(settings.playback_records_retention_days),
                dry_run=False,
                trigger="scheduler",
            )
            logger.info(
                "每日保留期清理完成 ops=%s mfr=%s playback=%s",
                res.get("deleted_operation_logs"),
                res.get("deleted_monitor_file_records"),
                res.get("deleted_playback_records"),
            )
            # R2-152: 同步执行到期软删除记录的定时真删清理
            db.commit()
        except Exception as exc:
            logger.warning("每日保留期清理失败: %s", type(exc).__name__)
    try:
        from app.services.drive_trash import purge_expired_soft_delete_items
        result = purge_expired_soft_delete_items(trigger="scheduler")
        logger.info("每日软删清理 purged=%s failed=%s", result.get("purged"), result.get("failed"))
    except Exception as exc:
        logger.warning("每日软删除过期清理失败: %s", type(exc).__name__)


def run_daily_backup() -> None:
    """T20: 每日定时自动备份并按 backup_keep 仅清理历史 auto 备份。"""
    with SessionLocal() as db:
        try:
            from app.services.backup_scheduler import run_scheduled_backup

            run_scheduled_backup(db, trigger="scheduler")
        except Exception as exc:
            db.rollback()
            logger.warning("每日自动备份异常: %s", exc)


def run_offline_download_poll() -> None:
    """v2.9.0 / F-067: 定时轮询 115 等磁力离线下载进度，完成自动唤醒对应离线监控整理。"""
    from app.services.offline_downloads import has_pending_offline_hint, poll_offline_tasks

    if has_pending_offline_hint() is False:
        return
    if _skip_if_scheduler_paused("磁力离线下载进度轮询"):
        return
    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        "scheduler:run_offline_download_poll",
        kind="scheduler",
        module="offline_downloads",
        action="poll",
        name="磁力离线下载进度轮询",
        stage="polling",
        progress="正在检查离线下载任务状态...",
        timeout_seconds=180.0,
    ):
        with SessionLocal() as db:
            try:
                res = poll_offline_tasks(db, trigger="scheduler")
                if int(res.get("checked") or 0) > 0:
                    logger.info(
                        "磁力离线进度轮询完成 checked=%s completed=%s woken=%s",
                        res.get("checked"),
                        res.get("completed"),
                        res.get("organize_woken"),
                    )
            except Exception as exc:
                db.rollback()
                logger.warning("磁力离线进度轮询失败: %s", exc)


def run_library_health_weekly() -> None:
    """v2.15.2 / v3.1.0: 每周一 08:07 执行只读媒体库健康五类扫描并发送周报通知（按官方内建扩展开关控制）。"""
    from app.services.builtin_extensions import is_builtin_module_enabled

    with SessionLocal() as _chk_db:
        if not is_builtin_module_enabled(_chk_db, "library_health"):
            return
    if _skip_if_scheduler_paused("媒体库健康周报扫描"):
        return
    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        "scheduler:run_library_health_weekly",
        kind="scheduler",
        module="library_health",
        action="weekly",
        name="媒体库健康周报扫描",
        stage="scanning",
        progress="正在执行媒体库健康五类只读体检...",
        timeout_seconds=900.0,
    ):
        try:
            from app.services.library_health import run_library_health_job

            res = run_library_health_job(
                root="/",
                trigger="scheduler",
                action="weekly",
                send_notify=True,
            )
            logger.info(
                "媒体库健康周报完成 videos=%s works=%s counts=%s",
                res.get("total_videos"),
                res.get("total_works"),
                res.get("counts"),
            )
        except Exception as exc:
            logger.warning("媒体库健康周报执行失败: %s", exc)


def run_flush_quiet_notifications() -> None:
    """v2.15.4 / F-071: 静默聚合窗口结束后合并推送暂存通知。"""
    from app.services.notifications.sender import flush_pending_notifications, has_quiet_pending_notifications

    if not has_quiet_pending_notifications():
        return
    with SessionLocal() as db:
        try:
            db.info["notification_worker"] = True
            flushed = flush_pending_notifications(db)
            if flushed > 0:
                db.commit()
                logger.info("夜间合并通知已发出 count=%s", flushed)
            else:
                db.rollback()
        except Exception as exc:
            db.rollback()
            logger.warning("刷新静默聚合通知失败: %s", exc)


def run_edge_nodes_health_check() -> None:
    """v2.52.0 / edge-v1.1: 巡检边缘网关节点心跳，超时 180s 触发异步去重离线告警。"""
    try:
        from app.services import core_client

        res = core_client.check_edge_nodes_offline_alerts_safe()
        if int(res.get("checked_alerted") or 0) > 0:
            logger.info("边缘网关离线巡检触发告警 count=%s", res["checked_alerted"])
    except Exception as exc:
        logger.warning("边缘网关离线巡检失败: %s", exc)


def run_magnet_subscriptions_poll() -> None:
    """v2.36.0: 定时轮询已启用的磁力搜索订阅并自动提交 115 离线下载。"""
    if _skip_if_scheduler_paused("115 磁力订阅源轮询"):
        return
    with SessionLocal() as db:
        try:
            from app.services.magnet_subscriptions import poll_magnet_subscriptions

            res = poll_magnet_subscriptions(db, trigger="scheduler")
            if int(res.get("submitted") or 0) > 0:
                logger.info("磁力订阅定时巡检完成 ran=%s submitted=%s", res.get("ran"), res.get("submitted"))
        except Exception as exc:
            db.rollback()
            logger.warning("磁力订阅定时巡检失败: %s", exc)


def run_daily_site_checkins() -> None:
    """每日定时站点签到（聚影 jying.top + HDHive/re0.me）。"""
    if _skip_if_scheduler_paused("资源站点每日自动签到"):
        return
    _run_checkins(sites=True)


def run_daily_subscription_digest() -> None:
    """v2.41.4: 每日定时发送订阅与入库汇总日报（默认 21:30 Asia/Shanghai）。"""
    if _skip_if_scheduler_paused("每日订阅与入库汇总日报"):
        return
    with SessionLocal() as db:
        try:
            from app.services.notifications.daily_digest import send_daily_subscription_digest

            res = send_daily_subscription_digest(db, trigger="scheduler", force=False)
            db.commit()
            logger.info("每日订阅与入库日报完成: sent=%s skipped=%s", res.get("sent"), res.get("skipped"))
        except Exception as exc:
            db.rollback()
            logger.warning("每日订阅与入库日报发送失败: %s", exc)


def run_cas_auto_reconcile_job() -> None:
    """v2.45.0: 夜间低峰定时增量补漏 CAS 清单任务。"""
    if _skip_if_scheduler_paused("CAS 自动补漏任务"):
        return
    try:
        from app.services.cas_automation import run_cas_auto_reconcile

        res = run_cas_auto_reconcile(trigger="schedule", force_ignore_quiet=False)
        logger.info("CAS 自动补漏任务执行完成: %s", res.get("summary") or res)
    except Exception as exc:
        logger.warning("CAS 自动补漏定时任务执行失败: %s", exc)


def run_scheduled_plugin_job(plugin_key: str) -> None:
    """v2.46.0: APScheduler 定时触发单个 schedule 自定义插件（受全局暂停开关、心跳与沙箱保护）。"""
    if _skip_if_scheduler_paused(f"定时插件:{plugin_key}"):
        return

    from app.services import task_heartbeat
    from app.services.plugin_triggers import run_scheduled_plugin_now

    with task_heartbeat.start_task(
        f"plugin_schedule:{plugin_key}",
        kind="scheduler",
        module="plugins",
        action="scheduled_plugin",
        name=f"定时插件：{plugin_key}",
        stage="running",
        timeout_seconds=120.0,
    ):
        try:
            res = run_scheduled_plugin_now(plugin_key, triggered_by="scheduler")
            logger.info("定时插件执行完毕 key=%s ok=%s msg=%s", plugin_key, res.get("ok"), res.get("message"))
        except Exception as exc:
            logger.warning("定时插件执行异常 key=%s err=%s", plugin_key, exc)


task_scheduler_manager = TaskSchedulerManager()
