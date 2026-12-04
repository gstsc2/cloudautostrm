"""v2.41.4: 每日订阅与入库汇总日报（零 DB 迁移，复用 notification_templates 配置与 send_runtime）。"""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta, timezone
import json
import logging
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services.notifications.sender import load_notify_templates, send_runtime
from app.services.notifications.task_notify import extract_root_new_files

logger = logging.getLogger(__name__)

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _day_utc_bounds(target_date: date | None = None) -> tuple[date, datetime, datetime]:
    """将 Asia/Shanghai 自然日转为 naive UTC 起止时间（兼容 SQLite / MySQL 时间列查询）。"""
    local_day = target_date or datetime.now(_SHANGHAI_TZ).date()
    start_local = datetime.combine(local_day, dt_time.min, tzinfo=_SHANGHAI_TZ)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    return local_day, start_utc, end_utc


def build_daily_subscription_digest(
    db: Session,
    *,
    target_date: date | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """汇总指定日期（默认今日 Asia/Shanghai）的订阅、转存、整理入库与异常状态。"""
    local_day, start_utc, end_utc = _day_utc_bounds(target_date)
    day_str = local_day.strftime("%Y-%m-%d")

    all_drama_tasks = list(
        db.scalars(select(Task).where(Task.task_type == "drama").order_by(Task.id.asc())).all()
    )
    tasks_by_id = {int(t.id): t for t in all_drama_tasks}
    enabled_tasks = [t for t in all_drama_tasks if bool(t.enabled)]
    waiting_search_tasks = [t for t in enabled_tasks if not str(getattr(t, "shareurl", "") or "").strip()]
    added_today = [
        t
        for t in all_drama_tasks
        if getattr(t, "created_at", None) is not None and start_utc <= t.created_at < end_utc
    ]

    # 今日追剧执行记录
    exec_rows = list(
        db.scalars(
            select(TaskExecution)
            .where(TaskExecution.started_at >= start_utc, TaskExecution.started_at < end_utc)
            .order_by(TaskExecution.id.asc())
        ).all()
    )
    saved_by_task: dict[str, int] = {}
    failed_exec_names: list[str] = []
    total_saved_files = 0
    for ex in exec_rows:
        t = tasks_by_id.get(int(ex.task_id)) if getattr(ex, "task_id", None) else None
        tname = str(getattr(t, "taskname", "") or f"任务#{ex.task_id}")
        st = str(getattr(ex, "status", "") or "").lower()
        if st == "success":
            names = extract_root_new_files(getattr(ex, "tree_summary", None))
            cnt = len(names)
            if cnt > 0:
                total_saved_files += cnt
                saved_by_task[tname] = saved_by_task.get(tname, 0) + cnt
        elif st == "failed":
            msg = str(getattr(ex, "message", "") or "执行失败").strip()[:48]
            label = f"《{tname}》（{msg}）"
            if label not in failed_exec_names:
                failed_exec_names.append(label)

    # 今日监控整理入库记录
    org_runs = list(
        db.scalars(
            select(MonitorOrganizeRun)
            .where(MonitorOrganizeRun.started_at >= start_utc, MonitorOrganizeRun.started_at < end_utc)
            .order_by(MonitorOrganizeRun.id.asc())
        ).all()
    )
    org_run_ids = [int(r.id) for r in org_runs]
    organized_works: dict[str, int] = {}
    total_organized_files = 0
    strm_added_total = 0
    emby_refresh_ok = 0
    org_failed_runs = 0
    for r in org_runs:
        if str(getattr(r, "status", "") or "").lower() == "failed":
            org_failed_runs += 1
        try:
            st_obj = json.loads(r.stats_json or "{}") if r.stats_json else {}
        except Exception:
            st_obj = {}
        pa = st_obj.get("post_actions") if isinstance(st_obj, dict) else None
        if isinstance(pa, dict):
            strm_obj = pa.get("strm") if isinstance(pa.get("strm"), dict) else {}
            strm_added_total += int(strm_obj.get("added") or strm_obj.get("added_files") or 0)
            ref_obj = pa.get("refresh") if isinstance(pa.get("refresh"), dict) else {}
            emby_refresh_ok += int(ref_obj.get("success") or 0)

    if org_run_ids:
        applied_items = list(
            db.scalars(
                select(MonitorOrganizePlanItem).where(
                    MonitorOrganizePlanItem.run_id.in_(org_run_ids),
                    MonitorOrganizePlanItem.status == "applied",
                )
            ).all()
        )
        for it in applied_items:
            total_organized_files += 1
            wt = str(getattr(it, "title", "") or getattr(it, "origin_name", "") or "未知作品").strip()
            wy = getattr(it, "year", None)
            wkey = f"{wt} ({wy})" if (wt and wy) else wt
            organized_works[wkey] = organized_works.get(wkey, 0) + 1

    title = f"📅 每日订阅与入库日报（{day_str}）"
    lines: list[str] = [
        f"订阅总览：启用 {len(enabled_tasks)} 项（共 {len(all_drama_tasks)} 项）｜待搜源 {len(waiting_search_tasks)} 项",
    ]
    if added_today:
        added_names = "、".join(f"《{t.taskname}》" for t in added_today[:8])
        if len(added_today) > 8:
            added_names += f" 等 {len(added_today)} 项"
        lines.append(f"📌 今日新增订阅（{len(added_today)}）：{added_names}")
    else:
        lines.append("📌 今日新增订阅：0 项")

    if saved_by_task:
        saved_parts = "、".join(f"《{k}》+{v}集" for k, v in list(saved_by_task.items())[:8])
        if len(saved_by_task) > 8:
            saved_parts += f" 等 {len(saved_by_task)} 部"
        lines.append(f"🎬 今日转存更新（共 {total_saved_files} 个文件）：{saved_parts}")
    else:
        lines.append("🎬 今日转存更新：暂无新转存文件")

    if organized_works:
        org_parts = "、".join(f"《{k}》×{v}" for k, v in list(organized_works.items())[:8])
        if len(organized_works) > 8:
            org_parts += f" 等 {len(organized_works)} 部"
        post_note = f"（STRM +{strm_added_total}，媒体库刷新 {emby_refresh_ok} 次）" if (strm_added_total or emby_refresh_ok) else ""
        lines.append(f"📦 今日整理入库（共 {total_organized_files} 个文件）：{org_parts}{post_note}")
    else:
        lines.append("📦 今日整理入库：暂无新增入库文件")

    if failed_exec_names or org_failed_runs:
        err_bits: list[str] = []
        if failed_exec_names:
            err_bits.append("追剧失败：" + "、".join(failed_exec_names[:5]))
        if org_failed_runs:
            err_bits.append(f"监控整理失败 {org_failed_runs} 次")
        lines.append("⚠️ 今日异常：" + "；".join(err_bits))
    else:
        lines.append("✅ 今日运行无异常")

    body = "\n".join(lines)
    stats = {
        "date": day_str,
        "enabled_tasks": len(enabled_tasks),
        "total_tasks": len(all_drama_tasks),
        "waiting_search_tasks": len(waiting_search_tasks),
        "added_today": len(added_today),
        "saved_files": total_saved_files,
        "saved_works": len(saved_by_task),
        "organized_files": total_organized_files,
        "organized_works": len(organized_works),
        "strm_added": strm_added_total,
        "emby_refresh_ok": emby_refresh_ok,
        "failed_tasks": len(failed_exec_names),
        "failed_org_runs": org_failed_runs,
    }
    return title, body, stats


def send_daily_subscription_digest(
    db: Session,
    *,
    trigger: str = "scheduler",
    force: bool = False,
    target_date: date | None = None,
) -> dict[str, Any]:
    """发送每日订阅与入库日报；支持定时任务自动执行与手动立即试发。"""
    tpl = load_notify_templates(db)
    if not force and not bool(tpl.get("daily_digest_enabled", True)):
        return {"ok": True, "skipped": "disabled", "sent": 0, "title": "", "body": "", "stats": {}}

    title, body, stats = build_daily_subscription_digest(db, target_date=target_date)
    results = send_runtime(
        db,
        title,
        body,
        event_key="daily_subscription_digest",
        ctx={
            "task_name": title,
            "title_year": title,
            "reason": body,
            "summary": body,
            "count": int(stats.get("saved_files") or 0) + int(stats.get("organized_files") or 0),
        },
        bypass_dedup=bool(force),
        bypass_quiet_hours=bool(force),
    )
    ok_cnt = sum(1 for r in (results or []) if isinstance(r, dict) and r.get("ok"))
    return {
        "ok": ok_cnt > 0 or not results,
        "sent": ok_cnt,
        "total_channels": len(results or []),
        "title": title,
        "body": body,
        "stats": stats,
        "trigger": trigger,
    }
