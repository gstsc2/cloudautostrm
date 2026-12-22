"""工作流动作、指标与被动播放异常统计。"""
from __future__ import annotations

from collections import OrderedDict, deque
import json
import operator
import re
import threading
import time

from sqlalchemy import select
from sqlalchemy.orm import noload

from app.core.errors import ApiError
from app.db.session import session_scope
from app.models import DriveAccount, ExternalMediaTarget, MonitorOrganizeTask, MonitorSource, SyncTask, Task
from app.schemas.workflow import scrub
from app.services import core_client

_ORGANIZING: dict[int | str, int] = {}
_SCRAPING: set[int | str] = set()
_OPS = {">": operator.gt, ">=": operator.ge, "==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le}
_LABELS = {
    "新增文件数": "new_files", "问题条数": "issues_count", "待补媒体信息数": "missing_mediainfo",
    "已补媒体信息数": "mediainfo_written", "新生成快捷文件数": "strm_written", "子号播种数": "seeded_replicas",
    "释放空间MB": "freed_space_mb", "发现死链数": "deadlinks_found", "新推下载数": "pt_pushed_count",
    "安全退种数": "pt_retired_count",
}
DEFAULT_WORKFLOW_METRICS = dict.fromkeys(_LABELS.values(), 0)
_SOURCES = {
    "manual": "手动执行", "cron": "定时执行", "trial": "单步试跑",
    "event:tg_capture": "电报频道捕获新资源", "event:ingest_done": "新片整理入库完成",
    "event:risk_freeze": "账号触发风控冷却保护", "event:pt_download_done": "PT 种子下载完成",
    "event:replica_space_high": "副本或缓存空间达水位", "event:deadlink_confirmed": "发现确认失效死链",
    "event:offline_done": "网盘离线下载完成", "event:playback_error_spike": "播放报错短时激增",
}


def build_initial_context(workflow_name="", trigger_source="manual", metrics=None):
    return {**DEFAULT_WORKFLOW_METRICS, **(metrics or {}), "workflow_name": scrub(workflow_name),
            "trigger_source": scrub(trigger_source)}


def render_notify_template(text: str, ctx: dict) -> str:
    values = {key: ctx.get(key, 0) for key in DEFAULT_WORKFLOW_METRICS}
    values.update({label: values[key] for label, key in _LABELS.items()})
    values["工作流名称"] = values["workflow_name"] = ctx.get("workflow_name", "")
    values["trigger_source"] = ctx.get("trigger_source", "manual")
    values["触发来源"] = _SOURCES.get(values["trigger_source"], "事件触发")
    return re.sub(r"{([^{}]+)}", lambda m: str(values.get(m[1], m[0])), text)


_SAMPLE_LOCK = threading.Lock()
_ERRORS = deque()
_RECENT = OrderedDict()


def record_playback_error_sample(session_id, status_code, error_reason="", outcome="", *, now=None):
    from app.services import workflow_engine as engine

    if not engine.is_event_subscribed("playback_error_spike") or engine.in_workflow():
        return
    if status_code < 400 or status_code in (401, 416, 499):
        return
    if any(word in f"{error_reason} {outcome}".lower() for word in ("client_abort", "canceled", "cancelled")):
        return
    with _SAMPLE_LOCK:
        stamp = time.monotonic() if now is None else now
        while _ERRORS and stamp - _ERRORS[0] >= 300:
            _ERRORS.popleft()
        while _RECENT and stamp - _RECENT[next(iter(_RECENT))] >= 15:
            _RECENT.popitem(last=False)
        if session_id in _RECENT:
            return
        _RECENT[session_id] = stamp
        _ERRORS.append(stamp)
        count = len(_ERRORS)
        if count < 5:
            return
        _ERRORS.clear()
    engine.dispatch_workflow_event("playback_error_spike", {"issues_count": count})


def cancel_action(run_id):
    tid = _ORGANIZING.get(run_id)
    if tid is not None:
        from app.services.monitor_organize import runner
        runner.request_stop(tid)
    if run_id in _SCRAPING:
        from app.services.strm_scrape import scraper
        scraper.request_stop()


def _skip(ctx, reason):
    ctx["last_skip_reason"] = reason
    ctx["summary"] = reason
    return "skipped"


def _success(ctx, summary):
    ctx["summary"] = summary
    return "success"


def _result(ctx, res, summary):
    skipped = res.get("skipped")
    if skipped is True or (isinstance(skipped, str) and skipped) or res.get("reason") in (
        "no_prefix_url", "strm_disabled", "no_accounts", "no_scan_path",
    ):
        return _skip(ctx, "当前未配置可执行的目标或任务暂不可用")
    if res.get("ok") is False:
        raise RuntimeError("操作未完成，请查看对应模块的运行记录")
    return _success(ctx, summary)


def _drama(config, ctx, cancel, run_id):
    from app.extensions.runtime.drama_orchestrator import DramaRunOrchestrator
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.services.task_stream_runner import _post_process_stream_drama, _resolve_execution_saved_count

    with session_scope(auto_commit=False) as db:
        ids = [config["task_id"]] if config["task_id"] else db.scalars(select(Task.id).where(
            Task.task_type == "drama", Task.enabled.is_(True)).order_by(Task.id)).all()
    ok = failed = 0
    for tid in ids:
        if cancel.is_set():
            break
        with session_scope(auto_commit=False) as db:
            task = db.get(Task, tid, options=[noload(Task.executions)])
            if not task or task.task_type != "drama":
                raise ValueError("追剧任务不存在")
            db.expunge(task)
        exe = DramaRunOrchestrator.run_task_unified(None, task, entrypoint="workflow", keep_runtime_tree=True,
            persist_execution=True, repair_banned_after=True, audit_enabled=True, audit_source="workflow")
        ctx["new_files"] += _resolve_execution_saved_count(exe)
        if exe.status in ("success", "partial"):
            ok += 1
            if not config["skip_post_process"] and not cancel.is_set():
                _post_process_stream_drama(task, exe, log=ExecutionLog(), source_tag="workflow:drama",
                    sync_task_uids=None, notify_in_stream=False, session_factory=None)
        elif exe.status != "skipped":
            failed += 1
    ctx.update(drama_ok_count=ok, drama_failed_count=failed)
    if failed:
        raise RuntimeError(f"{failed} 个追剧任务执行失败")
    return _success(ctx, f"已完成 {ok} 个追剧任务") if ok else _skip(ctx, "暂无可执行的追剧任务")


def _organize(config, ctx, cancel, run_id):
    from app.services.monitor_organize import runner

    stmt = select(MonitorOrganizeTask.id)
    if config["task_id"]:
        stmt = stmt.where(MonitorOrganizeTask.id == config["task_id"])
    else:
        stmt = stmt.where(MonitorOrganizeTask.enabled.is_(True))
        if config["source_id"]:
            stmt = stmt.where(MonitorOrganizeTask.source_id == config["source_id"])
        else:
            stmt = stmt.join(MonitorSource, MonitorSource.id == MonitorOrganizeTask.source_id)
            stmt = stmt.where(MonitorSource.enabled.is_(True))
            if config["source_filter"] != "all_enabled":
                stmt = stmt.where(MonitorSource.source_type == config["source_filter"])
    with session_scope(auto_commit=False) as db:
        ids = db.scalars(stmt.order_by(MonitorOrganizeTask.id)).all()
    done = False
    for tid in ids:
        if cancel.is_set():
            break
        if runner.is_task_running(tid):
            continue
        with session_scope() as db:
            task = db.get(MonitorOrganizeTask, tid, options=[noload(MonitorOrganizeTask.runs)])
            source = db.get(MonitorSource, task.source_id, options=[noload("*")]) if task else None
            if not source:
                raise ValueError("整理任务或监控源不存在")
            if not config["task_id"] and not task.enabled:
                continue
            if not config["task_id"] and not config["source_id"]:
                if not source.enabled or config["source_filter"] not in ("all_enabled", source.source_type):
                    continue
            _ORGANIZING[run_id] = tid
            try:
                if cancel.is_set():
                    break
                run = runner.run_task(db, task, mode="apply", trigger="workflow",
                                      skip_post_actions=config["skip_post_actions"])
            finally:
                _ORGANIZING.pop(run_id, None)
            stats = json.loads(run.stats_json or "{}")
            applied = int(stats.get("applied") or 0)
            ctx["organized_files"] = ctx.get("organized_files", 0) + applied
            ctx["new_files"] += applied
            ctx["issues_count"] += int(stats.get("failed") or 0) + int(stats.get("needs_confirm") or 0)
            if run.status in ("failed", "stopped"):
                raise RuntimeError(run.message or "整理任务执行失败")
            done |= run.status != "skipped"
    if not done:
        return _skip(ctx, "暂无匹配的空闲整理任务")
    return _success(ctx, f"已整理 {ctx['organized_files']} 个文件")


def _strm(cfg, ctx, cancel, run_id):
    from app.services.dl302_strm import rebuild_dl302_strm, run_strm_sync

    with session_scope() as db:
        if cfg["mode"] == "rebuild_0api":
            if cfg["account_ids"]:
                return _skip(ctx, "本地重建不支持限定账号，已跳过以避免全库重建")
            res = rebuild_dl302_strm(db, trigger="workflow", skip_post_hooks=True)
        else:
            res = run_strm_sync(db, mode="incremental", account_ids=cfg["account_ids"],
                                refresh_first=cfg["refresh_first"], trigger="workflow", cancel_event=cancel)
    added = int(res.get("added") or res.get("added_files") or res.get("created") or 0)
    updated = int(res.get("updated") or res.get("updated_files") or 0)
    written = int(res.get("written") or added + updated)
    ctx["strm_written"] = written
    ctx["new_files"] = ctx["new_files"] or written
    if res.get("failed_dirs") or (isinstance(res.get("skipped"), list) and res["skipped"]):
        raise RuntimeError("部分网盘目录刷新失败，请查看影音快捷文件同步记录")
    return _result(ctx, res, f"已生成 {written} 个影音快捷文件")


def _mediainfo(cfg, ctx, cancel, run_id):
    from app.services.mediainfo_sync import sync_mediainfo_from_emby

    res = sync_mediainfo_from_emby(None, **cfg, trigger="workflow")
    if res.get("ok") is False and str(res.get("message", "")).startswith("未找到启用中的"):
        return _skip(ctx, "未启用支持编码信息同步的外部媒体库")
    ctx.update(mediainfo_written=int(res.get("written") or 0), unprobed_in_emby=int(res.get("unprobed_in_emby") or 0))
    return _result(ctx, res, f"已补齐 {ctx['mediainfo_written']} 项媒体编码信息")


def _health(cfg, ctx, cancel, run_id):
    from app.services.library_health import run_library_health_job

    res = run_library_health_job(**cfg, trigger="workflow", action="manual")
    issues = int(res.get("severe_total") or 0)
    ctx["issues_count"] += issues
    ctx.update(info_count=int(res.get("info_total") or 0), missing_mediainfo=int(res.get("missing_mediainfo_videos") or 0))
    return _result(ctx, res, f"发现 {issues} 项待处理问题")


def _refresh(cfg, ctx, cancel, run_id):
    from app.services.media_post import refresh

    with session_scope() as db:
        if cfg["target_id"]:
            target = db.get(ExternalMediaTarget, cfg["target_id"], options=[noload(ExternalMediaTarget.logs)])
            if not target:
                raise ValueError("媒体库目标不存在")
            db.expunge(target)
            db.commit()
            res = refresh.refresh_target(db, target, paths=cfg["paths"], trigger="workflow")
        else:
            res = refresh.refresh_all_enabled(db, paths=cfg["paths"], trigger="workflow")
    if res.get("message") == "no_enabled_target":
        return _skip(ctx, "未启用外部媒体库")
    ctx["refreshed_targets"] = int(res.get("success") or bool(res.get("ok")))
    if res.get("failed"):
        raise RuntimeError(f"有 {res['failed']} 个媒体库刷新失败")
    return _result(ctx, res, f"已刷新 {ctx['refreshed_targets']} 个媒体库")


def _seed(cfg, ctx, cancel, run_id):
    from app.services.routing_v2.replica_jobs import run_replica_jobs_batch_once

    res = run_replica_jobs_batch_once(limit=cfg["limit"], cancel_event=cancel)
    ctx["seeded_replicas"] = int(res.get("processed") or 0)
    return _result(ctx, res, f"已处理 {ctx['seeded_replicas']} 项子号补片任务")


def _notify(cfg, ctx, cancel, run_id):
    from app.services.notifications.sender import send_runtime

    title, content = (render_notify_template(cfg[k], ctx) for k in ("title", "content"))
    with session_scope() as db:
        db.info["notification_worker"] = True
        sent = send_runtime(db, title, content, channels=cfg["channels"] or None,
                            event_key=f"workflow:{run_id}:{cfg['event_category'] or 'notify'}",
                            ctx={**ctx, "event_category": cfg["event_category"]}, bypass_dedup=True)
    if not sent:
        return _skip(ctx, "当前没有可用的通知渠道")
    ctx["notified_channels"] = sum(1 for r in sent if isinstance(r, dict) and r.get("ok"))
    if not ctx["notified_channels"]:
        raise RuntimeError("通知发送失败")
    return _success(ctx, f"已向 {ctx['notified_channels']} 个渠道发送通知")


def _gate(cfg, ctx, cancel, run_id):
    passed = _OPS[cfg["op"]](int(ctx.get(cfg["metric"], 0)), cfg["threshold"])
    ctx["gate_passed"] = passed
    return _success(ctx, "条件满足") if passed else _skip(ctx, "条件未满足")


def _scrape(cfg, ctx, cancel, run_id):
    from app.services.strm_scrape import scraper

    if scraper.get_progress().get("running") or not scraper.begin_backfill_progress():
        return _skip(ctx, "已有刮削任务正在运行，本次自动跳过")
    _SCRAPING.add(run_id)
    try:
        if cfg["refresh_index_first"] and not cancel.is_set():
            with session_scope() as db:
                result = scraper.refresh_index(db, report_progress=True)
            if result.get("stopped"):
                stop_reason = str(result.get("reason") or "")
                stop_msg = str(result.get("message") or "刷新刮削索引已停止，本次未执行刮削")
                if stop_reason == "cancelled":
                    cancel.set()
                else:
                    scraper.finish_backfill_paused(stop_msg)
                    raise RuntimeError(stop_msg)
        if cancel.is_set():
            scraper.finish_backfill_paused()
            return _skip(ctx, "已停止刮削")
        with session_scope() as db:
            res = scraper.scrape_items(
                db, dir_prefix=cfg["dir_prefix"] or None, mode="missing_only", only_missing_nfo=True,
                download_images=cfg["download_posters"], download_episode_thumbs=cfg["download_episode_thumbs"],
                notify_emby=cfg["notify_emby"], concurrency=2, _lock_preacquired=True)
    except Exception:
        scraper.abort_backfill_progress("刮削异常中断")
        raise
    finally:
        _SCRAPING.discard(run_id)
    ctx["scraped_items"] = int(res.get("scraped") or 0)
    ctx["issues_count"] += int(res.get("failed") or 0)
    if res.get("stopped"):
        if str(res.get("reason") or "") in ("", "cancelled"):
            cancel.set()
        else:
            raise RuntimeError(str(res.get("message") or "刮削已停止"))
    if res.get("failed"):
        raise RuntimeError(f"已补全 {ctx['scraped_items']} 项，另有 {res['failed']} 项刮削失败")
    return _success(ctx, f"已增量补全 {ctx['scraped_items']} 项影视资料与海报")


def _cas(cfg, ctx, cancel, run_id):
    from app.services.cas_replica_gc import run_cas_replica_gc

    preview = cfg["preview_only"]
    res = run_cas_replica_gc(dry_run=preview, target_account_ids=cfg["account_ids"],
                             override_cold_days=cfg["cold_days"], override_max_space_gb=cfg["max_space_gb"] or None,
                             trigger="workflow")
    if res.get("skipped") and res.get("reason") == "pro_required":
        return _skip(ctx, "CAS 冷门副本自动回收属于 Pro 进阶能力，当前版本已跳过")
    count = ctx["reclaimed_replicas"] = res.get("candidate_count" if preview else "deleted_count", 0)
    freed = int(res.get("freed_bytes") or 0) // 1048576
    ctx["freed_space_mb"] += freed
    if preview:
        estimated = int(res.get("reclaimable_bytes") or 0) // 1048576
        return _result(ctx, res, f"秒传副本瘦身预演：可回收 {count} 个冷门副本（预计释放 {estimated} MB）")
    return _result(ctx, res, f"已回收 {count} 个冷门秒传副本，释放 {freed} MB")


def _sub(cfg, ctx, cancel, run_id):
    res = core_client.run_playback_replica_lru_cleanup_sync()
    freed = int(res.get("freed_bytes") or 0) // 1048576
    ctx["freed_space_mb"] += freed
    count = ctx["evicted_sub_caches"] = int(res.get("evicted_count") or 0)
    return _result(ctx, res, f"已清理 {count} 项子号冷门缓存，释放 {freed} MB")


def _sync(cfg, ctx, cancel, run_id):
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.extensions.runtime.sync_executor import SyncExecutor

    stmt = select(SyncTask).options(noload(SyncTask.executions), noload(SyncTask.snapshots))
    tid = cfg["sync_task_id"]
    with session_scope(auto_commit=False) as db:
        tasks = db.scalars(stmt.where(SyncTask.id == tid if tid else SyncTask.enabled.is_(True))
                           .order_by(SyncTask.id)).all()
        for task in tasks:
            db.expunge(task)
    if not tasks:
        return _skip(ctx, "暂无匹配的跨盘同步任务")
    strategy = {"force_refresh": True} if cfg["force_refresh"] else None
    ok = failed = 0
    for task in tasks:
        if cancel.is_set():
            break
        exe = SyncExecutor(db=None).run_sync_task(task, log=ExecutionLog(), strategy_override=strategy,
                                                 audit_source="workflow")
        ctx["new_files"] += int(json.loads(exe.stats_json or "{}").get("copied_files") or 0)
        if exe.status == "success":
            ok += 1
        elif exe.status != "skipped":
            failed += 1
    ctx["sync_ok_count"] = ok
    if failed:
        raise RuntimeError(f"{failed} 个跨盘同步任务未完成")
    return _success(ctx, f"已完成 {ok} 个跨盘同步搬迁任务") if ok else _skip(ctx, "跨盘同步任务已跳过")


def _deadlinks(cfg, ctx, cancel, run_id):
    from app.services.dl302_strm_parts.ghost_deadlink_ledger import cleanup_ghost_deadlinks

    preview = cfg["clean_mode"] == "review_only"
    res = cleanup_ghost_deadlinks(dry_run=preview, entry_keys=None)
    if res.get("ok") is False:
        return _skip(ctx, "影音快捷文件正在同步，已跳过复核")
    found = ctx["deadlinks_found"] = len(res["entries"])
    cleaned = ctx["deadlinks_cleaned"] = res["deleted_count"]
    ctx["issues_count"] += found - cleaned
    if preview:
        return _success(ctx, f"复核完成：当前共 {found} 条确认失效死链")
    return _success(ctx, f"已安全清理 {cleaned} 个本地失效快捷文件（发现 {found} 条）")


def _cache(cfg, ctx, cancel, run_id):
    from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role

    ids = cfg["account_ids"]
    if ids is None:
        stmt = select(DriveAccount).options(noload("*")).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.id)
        ids = []
        with session_scope(auto_commit=False) as db:
            for account in db.scalars(stmt):
                if not is_non_ingest_role(get_account_role(account)):
                    ids.append(account.id)
                    if len(ids) == 5:
                        break
    if not ids:
        return _skip(ctx, "没有可刷新的网盘账号")
    count = 0
    for aid in dict.fromkeys(ids):
        if cancel.is_set():
            break
        stats = refresh_drive_account_lsdir_paths(
            aid, savepath=cfg["target_path"], relative_dir_paths=None, source="workflow.drive_cache_refresh",
            recursive_savepath=cfg["recursive"], allow_static_path_rescan=True, wait_if_busy=True,
            max_wait_seconds=30.0, trigger_strm=False, cancel_event=cancel)
        if stats.failed_dirs or stats.paused:
            raise RuntimeError("部分目录刷新未完成，请查看网盘扫描记录")
        count += stats.scanned_dirs
    ctx["refreshed_dirs"] = count
    return _success(ctx, f"已精准刷新 {count} 个网盘目录缓存")


def _system(cfg, ctx, cancel, run_id):
    op = cfg["operation"]
    if op in ("safe_backup", "both"):
        from app.services.backup_restore import create_backup_snapshot
        with session_scope() as db:
            create_backup_snapshot(db, tag="workflow", include_secrets=False)
        if op == "safe_backup" or cancel.is_set():
            return _success(ctx, "已生成脱敏系统安全备份包")
    from app.services.selfcheck.runner import get_selfcheck_job, start_selfcheck_job

    res = start_selfcheck_job(include_drive_scan=False, include_api_smoke=False, include_static=False,
                              timeout_seconds=120.0, sync_for_test=True)
    job = get_selfcheck_job(res["job_id"])
    if not job or job["status"] not in ("completed", "failed"):
        raise RuntimeError("系统体检未完成")
    summary = job["summary"]
    passed = ctx["selfcheck_pass"] = int(summary["pass"])
    failed = ctx["selfcheck_fail"] = int(summary["fail"])
    ctx["issues_count"] += failed
    if op == "both":
        return _success(ctx, "已完成系统体检并生成脱敏安全备份包")
    return _success(ctx, f"系统体检完成：通过 {passed} 项，异常 {failed} 项")


_PT_SEARCH_LOCK = threading.Lock()
_PT_SEARCH_CURSOR_ID = 0
_PT_SEARCH_BATCH_SIZE = 10


def _select_pt_search_keywords(eligible: list[tuple[int, str]], *, batch_size: int = _PT_SEARCH_BATCH_SIZE) -> list[str]:
    """按 Task.id 轮转采集在更追剧关键词，消除硬截前 10 部导致新剧永久饥饿。"""
    global _PT_SEARCH_CURSOR_ID
    if not eligible:
        return []
    ordered = sorted(eligible, key=lambda item: item[0])
    with _PT_SEARCH_LOCK:
        if _PT_SEARCH_CURSOR_ID > 0:
            start_idx = next((idx for idx, (tid, _) in enumerate(ordered) if tid > _PT_SEARCH_CURSOR_ID), 0)
        else:
            start_idx = 0
        rotated = ordered[start_idx:] + ordered[:start_idx]
        picked = rotated[:max(1, batch_size)]
        _PT_SEARCH_CURSOR_ID = picked[-1][0]
    return [name for _, name in picked]


def _pt_search(cfg, ctx, cancel, run_id):
    from app.extensions.runtime.drama_orchestrator import evaluate_drama_schedule_skip_reason
    from app.services.pt_qb import orchestrator

    if cfg["mode"] == "rss_poll":
        res = orchestrator.poll_rss_and_push(max_push=cfg["max_push"], trigger="workflow", cancel=cancel)
    else:
        keywords = [cfg["keyword"]] if cfg["keyword"] else []
        if not keywords:
            with session_scope(auto_commit=False) as db:
                stmt = select(Task.id, Task.taskname, Task.enddate).where(Task.enabled.is_(True), Task.task_type == "drama")
                eligible = [
                    (int(tid), name.strip())
                    for tid, name, end in db.execute(stmt.order_by(Task.id))
                    if (name or "").strip() and not evaluate_drama_schedule_skip_reason({"enddate": end})
                ]
            keywords = _select_pt_search_keywords(eligible, batch_size=_PT_SEARCH_BATCH_SIZE)
        if not keywords:
            return _skip(ctx, "暂无在更追剧任务")
        res = orchestrator.search_and_push(keywords, max_push=cfg["max_push"], cancel=cancel)
    pushed = res["summary"]["pushed"]
    ctx["pt_pushed_count"] += pushed
    if res["errors"]:
        raise RuntimeError(f"已推送 {pushed} 项下载，部分站点查询或推送失败")
    return _success(ctx, f"已从 PT 站点优选推送 {pushed} 项下载任务" if pushed else "暂无符合保号规则的新种")


def _pt_retire(cfg, ctx, cancel, run_id):
    from app.services.pt_qb.orchestrator import execute_retire

    res = execute_retire(dry_run=cfg["preview_only"], delete_source_files=cfg["delete_files_if_hardlinked"],
                         trigger="workflow")
    count, freed = res["retired_count"], res["freed_bytes"] // 1048576
    errors = res.get("errors") or []
    ctx["pt_retired_count"] += count
    ctx["freed_space_mb"] += freed
    if errors:
        err_count = len(errors)
        ctx["issues_count"] += err_count
        if cfg["preview_only"]:
            return _success(ctx, f"退种预演完成：发现 {count} 个达标种子，{err_count} 个检查失败")
        return _success(ctx, f"已安全退种 {count} 个（释放 {freed} MB），{err_count} 个失败")
    if cfg["preview_only"]:
        return _success(ctx, f"退种预演完成：发现 {count} 个达标种子")
    return _success(ctx, f"已安全退种 {count} 个（释放 {freed} MB）")


ACTION_HANDLERS = {
    "drama_run_task": _drama, "pt_search_push": _pt_search, "pt_safe_retire": _pt_retire,
    "organize_run_task": _organize, "strm_generate": _strm, "mediainfo_sync": _mediainfo,
    "metadata_poster_complete": _scrape, "media_library_refresh": _refresh,
    "cas_replica_slim": _cas, "sub_cache_slim": _sub, "replica_seed_batch": _seed,
    "cross_drive_sync_migrate": _sync, "library_health_scan": _health,
    "deadlink_review_clean": _deadlinks, "drive_cache_refresh": _cache,
    "system_check_or_backup": _system, "condition_gate": _gate, "notify_dispatch": _notify,
}


def run_action(kind, cfg, ctx, cancel, run_id):
    pt_skip = "未启用 PT 下载扩展，已温和跳过"
    core_skip = "核心服务不可用，已跳过"
    if kind in ("cas_replica_slim", "sub_cache_slim", "replica_seed_batch") and core_client.get_core_mode() == "absent":
        return _skip(ctx, core_skip)
    if kind in ("pt_search_push", "pt_safe_retire"):
        from app.services.pt_qb import is_pt_qb_enabled
        from app.services.pt_qb.config_store import load_config
        if not is_pt_qb_enabled() or not load_config().qb.url.strip():
            return _skip(ctx, pt_skip)
    try:
        return ACTION_HANDLERS[kind](cfg, ctx, cancel, run_id)
    except ApiError as exc:
        if exc.code == "PT_QB_PLUGIN_DISABLED":
            return _skip(ctx, pt_skip)
        if exc.code == "CORE_ENGINE_UNAVAILABLE":
            return _skip(ctx, core_skip)
        raise
