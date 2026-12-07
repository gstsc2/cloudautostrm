"""T6: 调度日历聚合服务（聚合 APScheduler + 工作流 Cron + 三项调度器配置 + 冲突分钟检测 + oplog 耗时/失败统计）。"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.operation_log import OperationLog
from app.services.drive_account_probe_scheduler import get_or_create_drive_account_probe_scheduler_setting
from app.services.task_scheduler import get_or_create_task_scheduler_setting
from app.services.tmdb_cache_scheduler import get_or_create_tmdb_cache_scheduler_setting

logger = logging.getLogger(__name__)

_LOCAL_TZ = ZoneInfo("Asia/Shanghai")

# 系统内置周期任务定义（用于调度器未启动时的兜底展示与名称映射）
_BUILTIN_JOB_CATALOG: list[dict[str, Any]] = [
    {
        "id": "sync_execution_recovery",
        "name": "同步执行超时回收",
        "category": "system",
        "module": "sync",
        "cron": "3-59/10 * * * *",
        "jitter": 20,
    },
    {
        "id": "playback_log_ingest",
        "name": "302 播放日志增量采集",
        "category": "system",
        "module": "playback",
        "interval_seconds": 10,
        "jitter": 3,
    },
    {
        "id": "subscriptions_auto_sync",
        "name": "豆瓣/MP 订阅自动同步",
        "category": "system",
        "module": "subscriptions",
        "cron": "6-59/15 * * * *",
        "jitter": 25,
    },
    {
        "id": "hdhive_daily_checkin",
        "name": "HDHive 每日签到",
        "category": "system",
        "module": "hdhive",
        "cron": "30 8 * * *",
        "jitter": 30,
    },
    {
        "id": "daily_strm_reconcile",
        "name": "每日孤儿 STRM 对账",
        "category": "system",
        "module": "strm_reconcile",
        "cron": "17 4 * * *",
        "jitter": 30,
    },
    {
        "id": "daily_retention_cleanup",
        "name": "每日历史日志保留期清理",
        "category": "system",
        "module": "maintenance",
        "cron": "30 4 * * *",
        "jitter": 30,
    },
    {
        "id": "daily_backup",
        "name": "每日自动安全备份",
        "category": "system",
        "module": "backup",
        "cron": "50 4 * * *",
        "jitter": 60,
    },
    {
        "id": "poll_offline_downloads",
        "name": "离线磁力任务状态轮询",
        "category": "system",
        "module": "offline",
        "cron": "2-59/5 * * * *",
        "jitter": 20,
    },
    {
        "id": "library_health_weekly",
        "name": "媒体库健康周报扫描",
        "category": "system",
        "module": "library_health",
        "cron": "7 8 * * mon",
        "jitter": 25,
    },
    {
        "id": "flush_quiet_notifications",
        "name": "静默期聚合通知刷新",
        "category": "system",
        "module": "notifications",
        "cron": "4-59/5 * * * *",
        "jitter": 15,
    },
    {
        "id": "daily_subscription_digest",
        "name": "每日订阅与入库汇总日报",
        "category": "system",
        "module": "notifications",
        "cron": "30 21 * * *",
        "jitter": 25,
    },
    {
        "id": "edge_nodes_health_check",
        "name": "边缘网关节点心跳巡检",
        "category": "system",
        "module": "dl2_edge",
        "cron": "2-59/2 * * * *",
        "jitter": 10,
    },
]

_JOB_FRIENDLY_NAMES: dict[str, tuple[str, str]] = {
    item["id"]: (item["name"], item["module"]) for item in _BUILTIN_JOB_CATALOG
}
_JOB_FRIENDLY_NAMES.update(
    {
        "drama_tasks": ("追剧任务定时批处理", "scheduler"),
        "drive_account_probe": ("网盘账号健康探测", "drive_probe"),
        "tmdb_cache_refresh": ("TMDB 元数据缓存刷新", "tmdb_cache"),
        "cas_auto_reconcile": ("CAS 自动化夜间低峰增量补漏", "cas"),
        "static_library_mtime_probe": ("静态大库父目录 mtime 轻探针", "lsdir_scan"),
        "poll_magnet_subscriptions": ("115 磁力订阅源轮询", "offline"),
        "site_daily_checkins": ("资源站点每日自动签到", "resource_search"),
    }
)


def _expand_trigger_minutes(trigger: Any, *, start_dt: datetime, end_dt: datetime, max_fires: int = 1500) -> list[datetime]:
    """展开未来窗口内所有触发时刻（去重到分钟级，防止高频 interval 刷屏冲突检测）。"""
    if trigger is None:
        return []
    # 秒级轮询任务（<60s）不计入分钟冲突矩阵（避免每分钟无条件 +1 干扰真实并发冲突判断）
    if isinstance(trigger, IntervalTrigger):
        if trigger.interval.total_seconds() < 60:
            return []
    fires: list[datetime] = []
    seen_minutes: set[tuple[int, int, int, int, int]] = set()
    prev: datetime | None = None
    cur = start_dt
    for _ in range(max_fires):
        try:
            nxt = trigger.get_next_fire_time(prev, cur)
        except Exception as exc:
            logger.debug("展开调度触发时刻失败: %s", exc)
            break
        if nxt is None or nxt > end_dt:
            break
        nxt_local = nxt.astimezone(_LOCAL_TZ)
        mkey = (nxt_local.year, nxt_local.month, nxt_local.day, nxt_local.hour, nxt_local.minute)
        if mkey not in seen_minutes:
            seen_minutes.add(mkey)
            fires.append(nxt_local)
        prev = nxt
        cur = nxt + timedelta(seconds=1)
    return fires


def _collect_oplog_stats(db: Session, *, hours: int = 24) -> dict[str, dict[str, Any]]:
    since_naive = (datetime.now(timezone.utc) - timedelta(hours=max(24, hours))).replace(tzinfo=None)
    rows = (
        db.execute(
            select(OperationLog)
            .where(OperationLog.started_at >= since_naive)
            .order_by(OperationLog.id.desc())
            .limit(2000)
        )
        .scalars()
        .all()
    )
    by_module: dict[str, dict[str, Any]] = {}
    for row in rows:
        mod = str(row.module or "").strip()
        if not mod:
            continue
        stat = by_module.get(mod)
        if stat is None:
            stat = {
                "last_run_at": row.started_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
                if row.started_at
                else None,
                "last_duration_ms": int(row.duration_ms or 0),
                "last_status": str(row.status or ""),
                "fail_count": 0,
                "total_runs": 0,
            }
            by_module[mod] = stat
        stat["total_runs"] += 1
        if str(row.status or "").lower() == "failed":
            stat["fail_count"] += 1
    return by_module


def _build_trigger_from_cron(cron_expr: str | None, tz_name: str = "Asia/Shanghai") -> Any:
    raw = str(cron_expr or "").strip()
    if not raw:
        return None
    try:
        return CronTrigger.from_crontab(raw, timezone=tz_name or "Asia/Shanghai")
    except Exception as exc:
        logger.debug("解析 cron 表达式失败 expr=%s err=%s", raw, exc)
        return None


def build_scheduler_calendar(db: Session, *, hours: int = 24) -> dict[str, Any]:
    hours_clamped = max(1, min(168, int(hours or 24)))
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(_LOCAL_TZ).replace(second=0, microsecond=0)
    end_local = now_local + timedelta(hours=hours_clamped)

    oplog_stats = _collect_oplog_stats(db, hours=hours_clamped)

    jobs_by_id: dict[str, dict[str, Any]] = {}
    triggers_by_id: dict[str, Any] = {}

    # 1. 读取运行中的 APScheduler jobs
    live_jobs = []
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        if task_scheduler_manager.scheduler is not None:
            live_jobs = list(task_scheduler_manager.scheduler.get_jobs())
    except Exception as exc:
        logger.debug("scheduler_calendar read live jobs failed: %s", exc)

    for job in live_jobs:
        jid = str(getattr(job, "id", "") or "").strip()
        if not jid:
            continue
        if jid.startswith("plugin_schedule:"):
            pkey = jid.split(":", 1)[1]
            friendly, mod_key = f"定时插件：{pkey}", "plugins"
        else:
            friendly, mod_key = _JOB_FRIENDLY_NAMES.get(jid, (jid, "workflow" if jid.startswith("workflow:") else "scheduler"))
        nxt = getattr(job, "next_run_time", None)
        trig = getattr(job, "trigger", None)
        jitter = getattr(trig, "jitter", None)
        stat = oplog_stats.get(mod_key, {})
        jobs_by_id[jid] = {
            "id": jid,
            "name": friendly,
            "category": "plugin" if jid.startswith("plugin_schedule:") else ("workflow" if jid.startswith("workflow:") else ("monitor" if jid.startswith("monitor") else "system")),
            "module": mod_key,
            "trigger": str(trig),
            "func": getattr(job, "func_ref", None) or getattr(getattr(job, "func", None), "__name__", ""),
            "next_run_time": nxt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if nxt else None,
            "jitter_seconds": int(jitter) if jitter is not None else 0,
            "enabled": True,
            "source": "apscheduler",
            "last_run_at": stat.get("last_run_at"),
            "last_duration_ms": stat.get("last_duration_ms"),
            "last_status": stat.get("last_status"),
            "fail_count": int(stat.get("fail_count") or 0),
            "total_runs": int(stat.get("total_runs") or 0),
        }
        triggers_by_id[jid] = trig

    # 2. 补充三项 DB 调度器配置（确保调度器关闭或单测环境下也能准确列出）
    cfg_specs = [
        ("drama_tasks", "追剧任务定时批处理", "scheduler", get_or_create_task_scheduler_setting(db)),
        ("drive_account_probe", "网盘账号健康探测", "drive_probe", get_or_create_drive_account_probe_scheduler_setting(db)),
        ("tmdb_cache_refresh", "TMDB 元数据缓存刷新", "tmdb_cache", get_or_create_tmdb_cache_scheduler_setting(db)),
    ]
    for jid, fname, mod_key, cfg in cfg_specs:
        enabled = bool(getattr(cfg, "enabled", False))
        cron_str = str(getattr(cfg, "crontab", "") or "").strip()
        tz_str = str(getattr(cfg, "timezone", "Asia/Shanghai") or "Asia/Shanghai")
        trig = _build_trigger_from_cron(cron_str, tz_str) if enabled else None
        if jid not in jobs_by_id:
            nxt = trig.get_next_fire_time(None, now_local) if trig else None
            stat = oplog_stats.get(mod_key, {})
            jobs_by_id[jid] = {
                "id": jid,
                "name": fname,
                "category": "configured",
                "module": mod_key,
                "trigger": f"cron[{cron_str}]" if cron_str else "disabled",
                "func": jid,
                "next_run_time": nxt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if nxt else None,
                "jitter_seconds": 30,
                "enabled": enabled,
                "source": "db_config",
                "last_run_at": stat.get("last_run_at"),
                "last_duration_ms": stat.get("last_duration_ms"),
                "last_status": stat.get("last_status"),
                "fail_count": int(stat.get("fail_count") or 0),
                "total_runs": int(stat.get("total_runs") or 0),
            }
            if enabled and trig is not None:
                triggers_by_id[jid] = trig

    # 3. 补充所有内置周期任务（调度器未启动时）
    try:
        from app.services.plugin_triggers import list_scheduled_plugin_jobs

        for sp in list_scheduled_plugin_jobs(db):
            sp_jid = f"plugin_schedule:{sp['plugin_key']}"
            if sp_jid in jobs_by_id:
                continue
            sp_trig = _build_trigger_from_cron(sp["cron"])
            sp_nxt = sp_trig.get_next_fire_time(None, now_local) if sp_trig else None
            jobs_by_id[sp_jid] = {
                "id": sp_jid,
                "name": f"定时插件：{sp['plugin_key']}",
                "category": "plugin",
                "module": "plugins",
                "trigger": f"cron[{sp['cron']}]",
                "func": sp_jid,
                "next_run_time": sp_nxt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if sp_nxt else None,
                "jitter_seconds": 15,
                "enabled": True,
                "source": "db_config",
                "last_run_at": None,
                "last_duration_ms": None,
                "last_status": None,
                "fail_count": 0,
                "total_runs": 0,
            }
            if sp_trig is not None:
                triggers_by_id[sp_jid] = sp_trig
    except Exception as sp_exc:
        logger.debug("scheduler_calendar collect scheduled plugins skipped: %s", sp_exc)

    for item in _BUILTIN_JOB_CATALOG:
        jid = item["id"]
        if jid in jobs_by_id:
            continue
        trig: Any = None
        if item.get("cron"):
            trig = _build_trigger_from_cron(item["cron"])
        elif item.get("interval_seconds"):
            trig = IntervalTrigger(seconds=int(item["interval_seconds"]))
        nxt = trig.get_next_fire_time(None, now_local) if trig else None
        stat = oplog_stats.get(item["module"], {})
        jobs_by_id[jid] = {
            "id": jid,
            "name": item["name"],
            "category": item["category"],
            "module": item["module"],
            "trigger": str(trig) if trig else "",
            "func": jid,
            "next_run_time": nxt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if nxt else None,
            "jitter_seconds": int(item.get("jitter") or 0),
            "enabled": True,
            "source": "builtin_catalog",
            "last_run_at": stat.get("last_run_at"),
            "last_duration_ms": stat.get("last_duration_ms"),
            "last_status": stat.get("last_status"),
            "fail_count": int(stat.get("fail_count") or 0),
            "total_runs": int(stat.get("total_runs") or 0),
        }
        if trig is not None:
            triggers_by_id[jid] = trig

    # 4. 24h 热力条与分钟级冲突组

    # 5. 按分钟展开触发矩阵，检测同一分钟 >= 3 个 job 的冲突桶
    minute_buckets: dict[datetime, list[str]] = defaultdict(list)
    for jid, trig in triggers_by_id.items():
        if not jobs_by_id.get(jid, {}).get("enabled", True):
            continue
        fires = _expand_trigger_minutes(trig, start_dt=now_local, end_dt=end_local)
        for dt in fires:
            if jid not in minute_buckets[dt]:
                minute_buckets[dt].append(jid)

    conflicts: list[dict[str, Any]] = []
    for dt in sorted(minute_buckets.keys()):
        jids = minute_buckets[dt]
        if len(jids) >= 3:
            conflicts.append(
                {
                    "minute": dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "local_time": dt.strftime("%Y-%m-%d %H:%M"),
                    "count": len(jids),
                    "job_ids": jids,
                    "job_names": [jobs_by_id[j]["name"] for j in jids if j in jobs_by_id],
                }
            )

    # 6. 按小时汇总 24h 热力条
    hourly_heatmap: list[dict[str, Any]] = []
    hour_start = now_local.replace(minute=0, second=0, microsecond=0)
    for h_offset in range(min(hours_clamped, 48)):
        h_dt = hour_start + timedelta(hours=h_offset)
        h_end = h_dt + timedelta(hours=1)
        total_fires = 0
        max_per_min = 0
        for dt, jids in minute_buckets.items():
            if h_dt <= dt < h_end:
                total_fires += len(jids)
                if len(jids) > max_per_min:
                    max_per_min = len(jids)
        hourly_heatmap.append(
            {
                "hour_iso": h_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "hour_label": h_dt.strftime("%H:00"),
                "date_label": h_dt.strftime("%m-%d"),
                "fire_count": total_fires,
                "max_per_minute": max_per_min,
                "has_conflict": max_per_min >= 3,
            }
        )

    # 7. 调度限流配额状态占位（按需扩展）
    quota_status: dict[str, Any] = {}

    jobs_list = sorted(jobs_by_id.values(), key=lambda x: (0 if x["enabled"] else 1, x["category"], x["id"]))
    return {
        "generated_at": now_utc.isoformat().replace("+00:00", "Z"),
        "hours": hours_clamped,
        "timezone": "Asia/Shanghai",
        "total_jobs": len(jobs_list),
        "enabled_jobs": sum(1 for j in jobs_list if j["enabled"]),
        "conflict_count": len(conflicts),
        "jobs": jobs_list,
        "hourly_heatmap": hourly_heatmap,
        "conflicts": conflicts[:100],
        "quota": quota_status,
    }
