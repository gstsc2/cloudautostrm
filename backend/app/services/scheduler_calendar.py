"""T6: 调度日历聚合服务（聚合 APScheduler + 工作流 Cron + 三项调度器配置 + 冲突分钟检测 + oplog 耗时/失败统计）。"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
import logging
import os
import re
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.workflow import WorkflowDefinition
from app.services.drive_account_probe_scheduler import get_or_create_drive_account_probe_scheduler_setting
from app.services.task_scheduler import get_or_create_task_scheduler_setting
from app.services.tmdb_cache_scheduler import get_or_create_tmdb_cache_scheduler_setting

logger = logging.getLogger(__name__)

_LOCAL_TZ = ZoneInfo("Asia/Shanghai")


def _is_library_health_plugin_enabled() -> bool:
    return str(os.getenv("ENABLE_LIBRARY_HEALTH_PLUGIN") or "0").strip() == "1"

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
        "pt_qb_rss_poll": ("PT 站点 RSS 自动搜种推种", "pt_qb"),
        "pt_qb_lifecycle_watch": ("PT 下载进度与保种巡检", "pt_qb"),
        "music_strm_sync": ("音乐流 STRM 定时同步", "music_strm"),
        "admission_ledger_retention": ("播放防风控账本过期清理", "playback"),
        "life_delta_115_poll": ("115 生活事件增量同步轮询", "lsdir_scan"),
        "listener_refresh": ("多网盘变更监听连接巡检", "lsdir_scan"),
        "license_rules_bundle_refresh": ("社区与风控规则包每日自动同步", "license"),
        "license_heartbeat_v2": ("授权状态每日静默续约检查", "license"),
        "drama_tasks": ("追剧任务定时批处理", "scheduler"),
        "drive_account_probe": ("网盘账号健康探测", "drive_probe"),
        "tmdb_cache_refresh": ("TMDB 元数据缓存刷新", "tmdb_cache"),
        "cas_auto_reconcile": ("CAS 自动化夜间低峰增量补漏", "cas"),
        "static_library_mtime_probe": ("静态大库父目录 mtime 轻探针", "lsdir_scan"),
        "poll_magnet_subscriptions": ("115 磁力订阅源轮询", "offline"),
        "site_daily_checkins": ("资源站点每日自动签到", "resource_search"),
        "storage_mutation_recovery": ("异常中断文件写入自动恢复", "sync"),
    }
)


_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_ZH = "一二三四五六日"


def _parse_weekday_index(token: str) -> int | None:
    t = token.strip().lower()
    if t in _WEEKDAYS:
        return _WEEKDAYS.index(t)
    if re.fullmatch(r"[0-6]", t):
        return int(t)
    return None


def _format_interval_seconds(total_seconds: float) -> str:
    if total_seconds >= 172800:
        days, rem = divmod(total_seconds, 86400)
        hours, remainder = divmod(rem, 3600)
        minutes, seconds = divmod(remainder, 60)
        parts = ((days, "天"), (hours, "小时"), (minutes, "分钟"), (seconds, "秒"))
    else:
        hours, remainder = divmod(max(0.0, total_seconds), 3600)
        minutes, seconds = divmod(remainder, 60)
        parts = ((hours, "小时"), (minutes, "分钟"), (seconds, "秒"))
    rendered = " ".join(f"{value:g} {unit}" for value, unit in parts if value)
    return f"每 {rendered}" if rendered else "每秒"


def _cron_label(fields: dict[str, str], raw: str) -> str:
    if any(fields[k] != "*" for k in ("year", "month", "week")) or fields["second"] != "0":
        return raw
    hour, minute, day, dow = fields["hour"], fields["minute"], fields["day"], fields["day_of_week"]
    if hour.isdigit() and minute.isdigit():
        clock = f"{int(hour):02d}:{int(minute):02d}"
        if day.isdigit() and 1 <= int(day) <= 31 and dow == "*":
            return f"每月 {int(day)} 日 {clock}"
        if day == "*":
            if dow == "*":
                return f"每天 {clock}"
            idx = _parse_weekday_index(dow)
            if idx is not None:
                return f"每周{_WEEKDAY_ZH[idx]} {clock}"
            if "-" in dow and dow.count("-") == 1:
                a, b = dow.split("-", 1)
                ia, ib = _parse_weekday_index(a), _parse_weekday_index(b)
                if ia is not None and ib is not None:
                    return f"每周{_WEEKDAY_ZH[ia]}至{_WEEKDAY_ZH[ib]} {clock}"
            if "," in dow:
                idxs = [_parse_weekday_index(p) for p in dow.split(",")]
                if idxs and all(i is not None for i in idxs):
                    joined = "、".join(_WEEKDAY_ZH[i] for i in idxs if i is not None)
                    return f"每周{joined} {clock}"
    if day != "*" or dow != "*":
        return raw
    hour_step = re.fullmatch(r"\*/(\d+)", hour)
    if hour_step and minute.isdigit():
        offset = f"（第 {int(minute)} 分）" if int(minute) else ""
        return f"每 {hour_step[1]} 小时{offset}"
    if hour == "*":
        if minute == "*":
            return "每分钟"
        step = re.fullmatch(r"(?:\*|(\d+)-59)/(\d+)", minute)
        if step:
            start, interval = step.groups()
            return f"每 {interval} 分钟" + (f"（第 {start} 分起）" if start else "")
        if re.fullmatch(r"\d+(?:,\d+)*", minute):
            return f"每小时第 {minute.replace(',', '、')} 分"
    return raw


def format_trigger_zh(trig: Any, raw_str: str = "") -> str:
    """兼容运行中的触发器和数据库返回的 cron[...]/interval[...]/date[...]，复杂规则保留原文。"""
    raw = raw_str or (str(trig) if trig is not None else "")
    if isinstance(trig, IntervalTrigger):
        return _format_interval_seconds(trig.interval.total_seconds())
    if not isinstance(trig, IntervalTrigger) and raw.startswith("interval[") and raw.endswith("]"):
        body = raw[9:-1].strip()
        m = re.fullmatch(r"(?:(\d+)\s+days?,\s*)?(\d+):(\d{2}):(\d{2})(?:\.\d+)?", body)
        if m:
            days = int(m.group(1) or 0)
            total_sec = days * 86400 + int(m.group(2)) * 3600 + int(m.group(3)) * 60 + int(m.group(4))
            return _format_interval_seconds(total_sec)
    if hasattr(trig, "run_date") and getattr(trig, "run_date", None) is not None:
        rd = trig.run_date
        if isinstance(rd, datetime):
            local_rd = rd.astimezone(_LOCAL_TZ) if rd.tzinfo else rd
            return f"单次定时 {local_rd.strftime('%Y-%m-%d %H:%M')}"
    if raw.startswith("date[") and raw.endswith("]"):
        m = re.search(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})", raw[5:-1])
        if m:
            return f"单次定时 {m.group(1)} {m.group(2)}"
    if raw.startswith("cron[") and raw.endswith("]"):
        expr = raw[5:-1].strip()
        parts = expr.split()
        # APScheduler 3.x 的 from_crontab 原样传递星期数字。仅原始五段式使用
        # Unix 编号，裸触发器和 cron[day_of_week='...'] 均按周一为 0 解读。
        numeric_dow = len(parts) == 5 and "=" not in expr and "/" not in parts[4] and re.search(r"\b[0-7]\b", parts[4])
        if numeric_dow or not isinstance(trig, CronTrigger):
            try:
                if re.fullmatch(r"\w+='[^']*'(?:, *\w+='[^']*')*", expr):
                    args = dict(re.findall(r"(\w+)='([^']*)'", expr))
                    if not args.keys() <= set(CronTrigger.FIELD_NAMES):
                        return raw
                    trig = CronTrigger(**args, timezone=_LOCAL_TZ)
                else:
                    if numeric_dow:
                        parts[4] = re.sub(r"\b[0-7]\b", lambda m: _WEEKDAYS[int(m[0]) - 1], parts[4])
                        expr = " ".join(parts)
                    trig = CronTrigger.from_crontab(expr, timezone=_LOCAL_TZ)
            except (TypeError, ValueError, KeyError):
                return raw
    if isinstance(trig, CronTrigger):
        return _cron_label({field.name: str(field) for field in trig.fields}, raw)
    return "已停用" if raw == "disabled" else raw


def _job_identity(jid: str) -> tuple[str, str, str]:
    if jid.startswith("plugin_schedule:"):
        return jid, "plugins", "plugin"
    if jid.startswith(("workflow:", "workflow_cron:")):
        return jid, "workflow", "workflow"
    if jid.startswith("monitor_source_"):
        return jid, "monitor_organize", "monitor"
    name, module = _JOB_FRIENDLY_NAMES.get(jid, (jid, "scheduler"))
    return name, module, "system"


def _localize_jobs(db: Session, jobs: dict[str, dict[str, Any]], triggers: dict[str, Any]) -> None:
    for jid, job in jobs.items():
        job["trigger_label"] = format_trigger_zh(triggers.get(jid), job["trigger"])

    for prefix, model, label, fallback in (
        ("monitor_source_", MonitorSource, "监控整理", "监控整理源"),
        ("workflow_cron:", WorkflowDefinition, "工作流", "定时工作流"),
        ("workflow:", WorkflowDefinition, "工作流", "定时工作流"),
    ):
        targets = {jid: jid[len(prefix):] for jid in jobs if jid.startswith(prefix)}
        ids = {int(key) for key in targets.values() if key.isdecimal()}
        names = {}
        if ids:
            rows = db.execute(select(model.id, model.name).where(model.id.in_(ids)))
            names = {str(key): name.strip() for key, name in rows if name and name.strip()}
        for jid, key in targets.items():
            jobs[jid]["name"] = f"{label}：{names[key]}" if key in names else f"{fallback} #{key}"

    plugins = [job for job in jobs.values() if job["category"] == "plugin"]
    if plugins:
        try:
            from app.services.plugin_hub import _CURATED_RECIPES
        except ImportError as exc:
            logger.debug("读取本地插件名称失败: %s", exc)
            display_names = {}
        else:
            display_names = {item["plugin_key"]: item.get("name") for item in _CURATED_RECIPES if item.get("plugin_key")}
        for job in plugins:
            key = job["id"].split(":", 1)[1]
            job["name"] = f"定时插件：{display_names.get(key) or key}"


def _expand_trigger_minutes(
    trigger: Any, *, start_dt: datetime, end_dt: datetime, first_fire: datetime | None = None,
) -> Iterator[datetime]:
    """按实际时刻筛选闭区间，再逐次返回所在分钟。保留已排定的首次触发（含抖动）。"""
    if trigger is None:
        return
    try:
        nxt = first_fire or trigger.get_next_fire_time(None, start_dt)
        while nxt is not None and nxt <= end_dt:
            if nxt >= start_dt:
                yield nxt.astimezone(_LOCAL_TZ).replace(second=0, microsecond=0)
            prev = nxt
            nxt = trigger.get_next_fire_time(prev, prev + timedelta(microseconds=1))
            if nxt is not None and nxt <= prev:
                break
    except Exception as exc:
        logger.debug("展开调度触发时刻失败: %s", exc)


_LIGHT_POLL_JOB_IDS: frozenset[str] = frozenset(
    {
        "pt_qb_lifecycle_watch",
        "admission_ledger_retention",
        "license_heartbeat_v2",
        "license_rules_bundle_refresh",
        "playback_log_ingest",
        "edge_nodes_health_check",
        "poll_offline_downloads",
        "flush_quiet_notifications",
        "life_delta_115_poll",
        "listener_refresh",
        "storage_mutation_recovery",
        "sync_execution_recovery",
    }
)


def _job_tier(job_id: str) -> str:
    return "light" if job_id in _LIGHT_POLL_JOB_IDS else "heavy"


def _collect_oplog_stats(db: Session, *, hours: int = 24) -> dict[str, dict[str, Any]]:
    since_naive = (datetime.now(timezone.utc) - timedelta(hours=max(24, hours))).replace(tzinfo=None)
    agg_rows = db.execute(
        select(
            OperationLog.module,
            func.count(OperationLog.id),
            func.sum(case((func.lower(OperationLog.status) == "failed", 1), else_=0)),
            func.max(OperationLog.id),
        )
        .where(
            OperationLog.started_at >= since_naive,
            OperationLog.module.is_not(None),
            OperationLog.module != "",
        )
        .group_by(OperationLog.module)
    ).all()

    merged_counts: dict[str, tuple[int, int, int]] = {}
    for raw_mod, total_cnt, fail_cnt, max_id in agg_rows:
        mod = str(raw_mod or "").strip()
        if not mod:
            continue
        prev_total, prev_fail, prev_max = merged_counts.get(mod, (0, 0, 0))
        merged_counts[mod] = (
            prev_total + int(total_cnt or 0),
            prev_fail + int(fail_cnt or 0),
            max(prev_max, int(max_id or 0)),
        )

    max_ids = [mid for _t, _f, mid in merged_counts.values() if mid > 0]
    if not max_ids:
        return {}

    latest_by_id: dict[int, tuple[Any, int, str]] = {}
    latest_rows = db.execute(
        select(
            OperationLog.id,
            OperationLog.started_at,
            OperationLog.duration_ms,
            OperationLog.status,
        ).where(OperationLog.id.in_(max_ids))
    ).all()
    for row_id, started_at, duration_ms, status in latest_rows:
        latest_by_id[int(row_id)] = (started_at, int(duration_ms or 0), str(status or ""))

    by_module: dict[str, dict[str, Any]] = {}
    for mod, (total_runs, fail_count, max_id) in merged_counts.items():
        started_at, duration_ms, status = latest_by_id.get(max_id, (None, 0, ""))
        by_module[mod] = {
            "last_run_at": (
                started_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
                if started_at
                else None
            ),
            "last_duration_ms": duration_ms,
            "last_status": status,
            "fail_count": fail_count,
            "total_runs": total_runs,
        }
    return by_module


def _build_scheduler_heatmap_and_conflicts(
    *,
    jobs_by_id: dict[str, dict[str, Any]],
    triggers_by_id: dict[str, Any],
    now_local: datetime,
    end_local: datetime,
) -> dict[str, Any]:
    # 峰值统计全部触发次数，冲突只计不同的重任务。
    hours_clamped = max(1, (end_local - now_local) // timedelta(hours=1))
    minute_start = now_local.replace(second=0, microsecond=0)
    hour_start = minute_start.replace(minute=0)
    grid_end = min(end_local, hour_start + timedelta(hours=hours_clamped) - timedelta(microseconds=1))
    minute_jobs: dict[datetime, Counter[str]] = defaultdict(Counter)
    for jid, trig in triggers_by_id.items():
        job = jobs_by_id[jid]
        if not job.get("enabled", True):
            continue
        first = job.get("next_run_time")
        for dt in _expand_trigger_minutes(
            trig, start_dt=now_local, end_dt=grid_end,
            first_fire=datetime.fromisoformat(first) if first else None,
        ):
            minute_jobs[dt][jid] += 1

    minute_buckets = [0] * max(1, hours_clamped * 60 - minute_start.minute)
    hourly_heatmap: list[dict[str, Any]] = []
    for offset in range(hours_clamped):
        h_dt = hour_start + timedelta(hours=offset)
        hourly_heatmap.append({
            "hour_iso": h_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "hour_label": h_dt.strftime("%H:00"),
            "date_label": h_dt.strftime("%m-%d"),
            "fire_count": 0,
            "heavy_fire_count": 0,
            "light_fire_count": 0,
            "max_per_minute": 0,
            "heavy_max_per_minute": 0,
            "has_conflict": False,
        })
    conflicts: list[dict[str, Any]] = []
    conflict_count = 0
    for dt, counts in sorted(minute_jobs.items()):
        hour_index = (dt - hour_start) // timedelta(hours=1)
        if hour_index >= hours_clamped:
            continue
        total = counts.total()
        heavy_ids = [j for j in counts if jobs_by_id[j].get("job_tier") != "light"]
        heavy = sum(counts[j] for j in heavy_ids)
        minute_buckets[(dt - minute_start) // timedelta(minutes=1)] = total
        hour = hourly_heatmap[hour_index]
        hour["fire_count"] += total
        hour["heavy_fire_count"] += heavy
        hour["light_fire_count"] += total - heavy
        hour["max_per_minute"] = max(hour["max_per_minute"], total)
        hour["heavy_max_per_minute"] = max(hour["heavy_max_per_minute"], heavy)
        if len(heavy_ids) >= 3:
            hour["has_conflict"] = True
            conflict_count += 1
            if len(conflicts) >= 100:
                continue
            conflicts.append(
                {
                    "minute": dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "local_time": dt.strftime("%Y-%m-%d %H:%M"),
                    "count": len(heavy_ids),
                    "job_ids": heavy_ids,
                    "job_names": [jobs_by_id[j]["name"] for j in heavy_ids],
                }
            )
    return {
        "minute_buckets": minute_buckets,
        "total_fires": sum(minute_buckets),
        "peak_per_minute": max(minute_buckets),
        "hourly_heatmap": hourly_heatmap,
        "conflict_count": conflict_count,
        "conflicts": conflicts,
    }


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
    now_local = now_utc.astimezone(_LOCAL_TZ)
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
        if not jid or (jid == "library_health_weekly" and not _is_library_health_plugin_enabled()):
            continue
        friendly, mod_key, category = _job_identity(jid)
        nxt = getattr(job, "next_run_time", None)
        trig = getattr(job, "trigger", None)
        jitter = getattr(trig, "jitter", None)
        stat = oplog_stats.get(mod_key, {})
        jobs_by_id[jid] = {
            "id": jid,
            "name": friendly,
            "category": category,
            "job_tier": _job_tier(jid),
            "module": mod_key,
            "trigger": str(trig),
            "func": getattr(job, "func_ref", None) or getattr(getattr(job, "func", None), "__name__", ""),
            "next_run_time": nxt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if nxt else None,
            "jitter_seconds": int(jitter) if jitter is not None else 0,
            "enabled": nxt is not None or not hasattr(job, "next_run_time"),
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
                "job_tier": _job_tier(jid),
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
                "job_tier": _job_tier(sp_jid),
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

    for item in (_BUILTIN_JOB_CATALOG if not live_jobs else ()):
        jid = item["id"]
        if jid in jobs_by_id or (jid == "library_health_weekly" and not _is_library_health_plugin_enabled()):
            continue
        trig: Any = None
        if item.get("cron"):
            trig = _build_trigger_from_cron(item["cron"])
        elif item.get("interval_seconds"):
            trig = IntervalTrigger(seconds=int(item["interval_seconds"]))
        # 未启动的 interval 没有运行时起点，不能用打开日历的时间虚构触发时刻。
        nxt = trig.get_next_fire_time(None, now_local) if trig and item.get("cron") else None
        stat = oplog_stats.get(item["module"], {})
        jobs_by_id[jid] = {
            "id": jid,
            "name": item["name"],
            "category": item["category"],
            "job_tier": _job_tier(jid),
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
        if nxt is not None:
            triggers_by_id[jid] = trig

    _localize_jobs(db, jobs_by_id, triggers_by_id)

    # 4-6. 展开触发矩阵、冲突检测与 24h 分级热力条
    schedule = _build_scheduler_heatmap_and_conflicts(
        jobs_by_id=jobs_by_id,
        triggers_by_id=triggers_by_id,
        now_local=now_local,
        end_local=end_local,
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
        "jobs": jobs_list,
        **schedule,
        "quota": quota_status,
    }
