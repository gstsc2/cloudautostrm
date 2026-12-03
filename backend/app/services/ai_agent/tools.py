"""v2.38.3 AI 智能体（Agent）全项目业务工具注册表与真实执行器。

覆盖 5 大业务领域共 32 个真实工具：
1. 媒体库整理、刮削 NFO、重命名与库内重整
2. STRM、302、三方对账、跨盘搬运与 Emby 刷库
3. 追剧任务、资源搜索、工作流与订阅求片
4. 网盘浏览、网盘账号日志与运维管理、系统概览/自检、日志排障与安全软删除
5. 通知渠道与企业微信双向智能体配置及连通性测试

三档风险级别：
- read  : 只读查询或 dry_run 预演，始终自动执行；
- medium: 常规写入（刷缓存/重建 STRM/刮削 NFO/重命名/整理/工作流/搬运不删源/通知与企微配置等），依 `auto_execute_medium` 决定自动或确认；
- high  : 高危操作（删除网盘作品或单集、搬运并删源等），强制生成待审批卡片，须人工点击「批准执行」。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.permissions import (
    DRIVE_ACCOUNT_READ,
    DRIVE_ACCOUNT_WRITE,
    NOTIFY_READ,
    NOTIFY_WRITE,
    SUBREQ_WRITE,
    TASK_READ,
    TASK_RUN,
    TASK_WRITE,
)
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.workflow import Workflow

logger = logging.getLogger(__name__)

_MAX_RESULT_CHARS = 12000


@dataclass(frozen=True)
class AgentToolSpec:
    name: str
    category: str  # organize | strm_playback | tasks_workflow | system_drive
    category_label: str
    label: str
    description: str
    default_risk: str  # read | medium | high
    required_permission: str | None
    parameters: dict[str, Any]
    handler: Callable[[Session, CurrentUser, dict[str, Any]], dict[str, Any]]
    risk_resolver: Callable[[dict[str, Any]], str] | None = None
    summary_builder: Callable[[dict[str, Any]], tuple[str, str]] | None = None

    def resolve_risk(self, args: dict[str, Any]) -> str:
        if self.risk_resolver is not None:
            return self.risk_resolver(args)
        return self.default_risk

    def build_approval_text(self, args: dict[str, Any]) -> tuple[str, str]:
        if self.summary_builder is not None:
            return self.summary_builder(args)
        args_preview = json.dumps(args, ensure_ascii=False)[:400]
        return f"执行：{self.label}", f"将调用 `{self.name}`，参数：{args_preview}"

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def to_catalog_item(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "category_label": self.category_label,
            "label": self.label,
            "description": self.description,
            "default_risk": self.default_risk,
            "required_permission": self.required_permission,
        }


def truncate_tool_output(data: Any) -> str:
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except Exception as exc:
        logger.warning("序列化工具输出失败，改用 str: %s", exc)
        text = str(data)
    if len(text) > _MAX_RESULT_CHARS:
        return text[: _MAX_RESULT_CHARS - 80] + "...(内容较长已截断，请缩小查询范围或分页查看)"
    return text


def _has_perm(current: CurrentUser, perm: str | None) -> bool:
    if not perm:
        return True
    perms = getattr(current, "permissions", None)
    if not perms:
        return False
    return perm in perms


def has_tool_permission(current: CurrentUser, perm: str | None) -> bool:
    """对外暴露的工具权限校验，严格遵循 Fail-Closed。"""
    return _has_perm(current, perm)


# =============================================================================
# 1. 媒体库整理、刮削 NFO、重命名与库内重整
# =============================================================================


def _tool_list_monitor_organize(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.models.system_config import SystemConfig
    from app.services.monitor_organize.episode_seq import normalize_variety_mode

    sources = db.execute(select(MonitorSource).order_by(MonitorSource.id.asc())).scalars().all()
    tasks = db.execute(select(MonitorOrganizeTask).order_by(MonitorOrganizeTask.id.asc())).scalars().all()
    cfg_row = db.execute(select(SystemConfig).where(SystemConfig.config_key == "monitor_organize")).scalars().first()
    raw_mode = None
    if cfg_row is not None and cfg_row.config_json:
        try:
            raw_mode = (json.loads(cfg_row.config_json) or {}).get("variety_episode_mode")
        except Exception as exc:
            logger.debug("parse monitor_organize config_json failed: %s", exc)
    mode = normalize_variety_mode(raw_mode)
    return {
        "global_variety_episode_mode": mode,
        "sources": [
            {
                "id": int(s.id),
                "name": str(s.name),
                "source_type": str(s.source_type),
                "account_name": s.account_name,
                "dir_path": s.dir_path,
                "enabled": bool(s.enabled),
                "last_scan_summary": s.last_scan_summary,
                "last_error": s.last_error,
            }
            for s in sources
        ],
        "tasks": [
            {
                "id": int(t.id),
                "name": str(t.name),
                "source_id": int(t.source_id),
                "target_root": t.target_root,
                "mode": t.mode,
                "action_type": t.action_type,
                "media_type": t.media_type,
                "variety_episode_mode": getattr(t, "variety_episode_mode", None),
                "enabled": bool(t.enabled),
                "last_error": getattr(t, "last_error", None),
            }
            for t in tasks
        ],
    }


def _tool_identify_media_filename(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from dataclasses import asdict, is_dataclass
    from app.services.monitor_organize.identify import identify_file

    file_name = str(args.get("file_name") or "").strip()
    parent_rel = str(args.get("parent_rel") or "").strip()
    media_type_hint = str(args.get("media_type") or "auto").strip() or "auto"
    if not file_name:
        return {"ok": False, "error": "file_name 不能为空"}
    res = identify_file(
        db,
        file_name=file_name,
        parent_dir=parent_rel,
        media_type_hint=media_type_hint,
        use_tmdb=bool(args.get("use_tmdb", True)),
        ai_enabled=bool(args.get("use_ai", True)),
    )
    payload = asdict(res) if is_dataclass(res) else res
    return {"ok": True, "result": payload}


def _tool_run_monitor_organize_task(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.monitor_organize import runner as mo_runner

    task_id = int(args.get("task_id") or 0)
    dry_run = bool(args.get("dry_run", True))
    task = db.get(MonitorOrganizeTask, task_id)
    if task is None:
        return {"ok": False, "error": f"整理任务 #{task_id} 不存在"}
    db.commit()
    run_mode = "dry_run" if dry_run else "apply"
    run = mo_runner.run_task(db, task, mode=run_mode, trigger="ai_agent")
    return {
        "ok": True,
        "run_id": int(getattr(run, "id", 0) or 0),
        "task_id": task_id,
        "task_name": str(task.name),
        "mode": run_mode,
        "status": str(getattr(run, "status", "") or ""),
        "summary": str(getattr(run, "summary", "") or ""),
        "planned_count": int(getattr(run, "planned_count", 0) or 0),
        "applied_count": int(getattr(run, "applied_count", 0) or 0),
        "needs_confirm_count": int(getattr(run, "needs_confirm_count", 0) or 0),
        "error_message": getattr(run, "error_message", None),
    }


def _tool_preview_library_repair(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import library_repair

    res = library_repair.preview_library_repair(
        db,
        root=str(args.get("root") or "/媒体库"),
        scope=str(args.get("scope") or "").strip() or None,
        media_type=str(args.get("media_type") or "auto"),
        account_name=str(args.get("account_name") or "").strip() or None,
        max_items=max(1, min(500, int(args.get("max_items") or 100))),
        use_tmdb=bool(args.get("use_tmdb", True)),
        ai_enabled=bool(args.get("ai_enabled", True)),
        include_variety=bool(args.get("include_variety", False)),
        ignore_path_prior=bool(args.get("ignore_path_prior", False)),
        do_rename=bool(args.get("do_rename", True)),
        do_move=bool(args.get("do_move", True)),
        target_dir=str(args.get("target_dir") or "").strip() or None,
        do_scrape=bool(args.get("do_scrape", False)),
        scrape_overwrite=bool(args.get("scrape_overwrite", True)),
    )
    db.commit()
    items = list(res.get("items") or [])
    planned = [it for it in items if str(it.get("action") or "") not in ("", "skip", "unchanged", "noop")]
    return {
        "ok": True,
        "plan_id": res.get("plan_id"),
        "root": res.get("root"),
        "account_name": res.get("account_name"),
        "options": {
            "do_rename": res.get("do_rename"),
            "do_move": res.get("do_move"),
            "target_dir": res.get("target_dir"),
            "do_scrape": res.get("do_scrape"),
            "scrape_overwrite": res.get("scrape_overwrite"),
        },
        "summary": res.get("summary") or {
            "total": len(items),
            "planned": len(planned),
        },
        "sample_planned": [
            {
                "src": it.get("src_path") or it.get("source_path"),
                "dst": it.get("dst_path") or it.get("target_path"),
                "action": it.get("action"),
                "status": it.get("status"),
                "reason": it.get("reason"),
            }
            for it in planned[:20]
        ],
    }


def _tool_apply_library_repair(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import library_repair

    plan_id = args.get("plan_id")
    if not plan_id:
        return {"ok": False, "error": "请先调用 preview_library_repair 获取 plan_id 后再执行应用"}
    res = library_repair.apply_library_repair(
        db,
        plan_id=int(plan_id),
        root=str(args.get("root") or "/媒体库"),
        account_name=str(args.get("account_name") or "").strip() or None,
        target_dir=str(args.get("target_dir") or "").strip() or None,
        dry_run=False,
        cleanup_empty_dirs=bool(args.get("cleanup_empty_dirs", False)),
        refresh_strm=bool(args.get("refresh_strm", True)),
        refresh_emby=bool(args.get("refresh_emby", False)),
        do_scrape=(bool(args["do_scrape"]) if "do_scrape" in args and args["do_scrape"] is not None else None),
        scrape_overwrite=(
            bool(args["scrape_overwrite"])
            if "scrape_overwrite" in args and args["scrape_overwrite"] is not None
            else None
        ),
        download_images=bool(args.get("download_images", True)),
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}


def _tool_renumber_variety_library(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.monitor_organize.renumber import renumber_variety

    strategy = str(args.get("strategy") or "slot").strip().lower()
    if strategy not in ("slot", "sequential"):
        strategy = "slot"
    extra_policy = str(args.get("extra_policy") or "same_season").strip().lower()
    if extra_policy not in ("same_season", "season00", "exclude"):
        extra_policy = "same_season"
    extra_keywords = args.get("extra_keywords")
    if isinstance(extra_keywords, str):
        extra_keywords = [seg.strip() for seg in extra_keywords.replace("，", ",").split(",") if seg.strip()]
    elif not isinstance(extra_keywords, list):
        extra_keywords = None
    res = renumber_variety(
        db,
        root=str(args.get("root") or "/媒体库"),
        account_name=str(args.get("account_name") or "").strip(),
        dry_run=bool(args.get("dry_run", True)),
        strategy=strategy,
        extra_policy=extra_policy,
        extra_keywords=extra_keywords,
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}


def _tool_scrape_strm_nfo(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.strm_scrape import scraper

    action = str(args.get("action") or "status").strip().lower()
    if action == "status":
        progress = scraper.get_progress()
        listing = scraper.list_items(
            db,
            dir_prefix=str(args.get("dir_prefix") or "").strip() or None,
            only_missing_nfo=bool(args.get("only_missing_nfo", False)),
            page=1,
            page_size=20,
        )
        return {
            "ok": True,
            "progress": progress,
            "summary": listing.get("summary"),
            "total": listing.get("total"),
            "sample_items": [
                {
                    "id": int(it.id),
                    "title": it.title,
                    "media_type": it.media_type,
                    "status": it.status,
                    "rel_path": it.rel_path,
                    "strm_path": it.rel_path,
                    "has_nfo": bool(it.has_nfo),
                }
                for it in (listing.get("items") or [])[:15]
            ],
        }
    if action == "refresh_index":
        res = scraper.refresh_index(db)
        db.commit()
        return {"ok": True, "action": "refresh_index", "result": res}
    if action == "run":
        db.commit()
        raw_mode = str(args.get("mode") or "missing").strip().lower()
        scrape_mode = "overwrite" if raw_mode in ("all", "overwrite") else "missing_only"
        res = scraper.scrape_items(
            db,
            dir_prefix=str(args.get("dir_prefix") or "").strip() or None,
            mode=scrape_mode,
            download_images=bool(args.get("download_images", True)),
            download_episode_thumbs=bool(args.get("download_episode_thumbs", True)),
        )
        db.commit()
        return {"ok": True, "action": "run", "result": res}
    return {"ok": False, "error": f"不支持的 action: {action}（可选 status / refresh_index / run）"}


# =============================================================================
# 2. STRM / 302 / 对账 / 跨盘搬运 / Emby
# =============================================================================


def _tool_check_strm_and_emby_health(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services import dl2_redirect, dl302_strm, emby_drift, native_cas, strm_health, three_way_reconcile

    hc = strm_health.run_strm_health_check(db, auto_heal=False)
    reconcile = dl302_strm.reconcile_orphan_strm_files(db, dry_run=True, trigger="ai_agent")
    three_way = three_way_reconcile.build_three_way_reconcile(db, sample_limit=20)
    drift = emby_drift.build_emby_drift_report(db)
    dl2_stats = dl2_redirect.dl2_stats.snapshot()
    cas_stats = native_cas.get_native_cas_engine_stats()
    return {
        "ok": True,
        "strm_health": {
            "checked": hc.get("checked"),
            "healthy": hc.get("healthy"),
            "broken": hc.get("broken"),
            "message": hc.get("message"),
        },
        "strm_reconcile": {
            "expected_count": reconcile.get("expected_count"),
            "disk_count": reconcile.get("disk_count"),
            "orphan_count": reconcile.get("orphan_count"),
        },
        "three_way_summary": three_way.get("summary"),
        "emby_drift": {
            "local_strm_count": drift.get("local_strm_count"),
            "strm_only_total": drift.get("strm_only_total"),
            "emby_only_total": drift.get("emby_only_total"),
            "targets": drift.get("targets"),
            "message": drift.get("message"),
        },
        "dl2_stats": {
            "enabled": dl2_stats.get("enabled"),
            "supported_drives": dl2_stats.get("supported_drives"),
            "hits": dl2_stats.get("hits"),
            "misses": dl2_stats.get("misses"),
            "p95_ms": dl2_stats.get("p95_ms"),
            "proxy_cache": dl2_stats.get("proxy_cache"),
        },
        "cas_engine": {
            "backend": cas_stats.get("backend"),
            "hash_cache_entries": cas_stats.get("hash_cache_entries"),
            "local_cas_files": cas_stats.get("local_cas_files"),
        },
    }


def _tool_sync_strm_files(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import dl302_strm

    mode = str(args.get("mode") or "full").strip().lower()
    if mode not in ("full", "incremental"):
        mode = "full"
    db.commit()
    res = dl302_strm.run_strm_sync(
        db,
        mode=mode,
        prune_orphans=bool(args.get("prune_orphans", False)),
        refresh_first=bool(args.get("refresh_first", False)),
        trigger="ai_agent",
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}


def _tool_refresh_drive_lsdir_cache(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.drive_account_lsdir_scan import (
        refresh_drive_account_lsdir_paths,
        trigger_drive_account_lsdir_scan,
    )

    account_name = str(args.get("account_name") or "").strip()
    account_id = args.get("account_id")
    row = None
    if account_id:
        row = db.get(DriveAccount, int(account_id))
    elif account_name:
        row = db.execute(select(DriveAccount).where(DriveAccount.name == account_name).limit(1)).scalars().first()
    if row is None:
        return {"ok": False, "error": f"未找到网盘账号（id={account_id}, name={account_name}）"}
    savepath = str(args.get("savepath") or "").strip()
    db.commit()
    if savepath:
        stats = refresh_drive_account_lsdir_paths(
            int(row.id),
            savepath=savepath,
            relative_dir_paths=[],
            source="ai_agent",
            recursive_savepath=True,
            wait_if_busy=True,
            max_wait_seconds=60.0,
            trigger_strm=bool(args.get("trigger_strm", True)),
        )
        return {
            "ok": True,
            "account": row.name,
            "savepath": savepath,
            "scanned_dirs": int(getattr(stats, "scanned_dirs", 0) or 0),
            "scanned_files": int(getattr(stats, "scanned_files", 0) or 0),
        }
    queued = trigger_drive_account_lsdir_scan(int(row.id), source="ai_agent")
    return {"ok": True, "account": row.name, "mode": "full_queued", "queued": bool(queued)}


def _tool_refresh_emby_media_targets(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.media_post import refresh as media_refresh

    target_name = str(args.get("target_name") or "").strip()
    stmt = select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))
    if target_name:
        stmt = stmt.where(ExternalMediaTarget.name == target_name)
    targets = db.execute(stmt).scalars().all()
    if not targets:
        return {"ok": False, "error": "没有匹配的已启用外部媒体库目标"}
    results = []
    for t in targets:
        outcome = media_refresh.refresh_target(db, t, trigger="ai_agent")
        results.append({"target_id": int(t.id), "name": t.name, "kind": t.kind, **outcome})
    db.commit()
    return {"ok": True, "results": results}


def _tool_list_migrate_jobs(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import library_migrate

    limit = max(1, min(30, int(args.get("limit") or 10)))
    return {"ok": True, "jobs": library_migrate.list_jobs(db, limit=limit)}


def _tool_migrate_library_work(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import library_migrate

    work_path = str(args.get("work_path") or "").strip()
    if not work_path:
        return {"ok": False, "error": "work_path 不能为空"}
    res = library_migrate.submit(
        db,
        work_path=work_path,
        src_account_name=str(args.get("src_account_name") or "").strip(),
        dst_account_name=str(args.get("dst_account_name") or "").strip(),
        dst_path=str(args.get("dst_path") or "").strip(),
        switch_strm=bool(args.get("switch_strm", True)),
        delete_src=bool(args.get("delete_src", False)),
        conflict_policy=str(args.get("conflict_policy") or "skip"),
        transfer_backend=str(args.get("transfer_backend") or "native"),
        dry_run=bool(args.get("dry_run", True)),
        actor=f"ai_agent:{getattr(current.user, 'username', '')}",
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}


# =============================================================================
# 3. 追剧任务 / 资源搜索 / 工作流 / 订阅求片
# =============================================================================


def _tool_list_drama_tasks(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services.tasks import list_tasks

    rows = list_tasks(db)
    return {
        "ok": True,
        "total": len(rows),
        "tasks": [
            {
                "id": int(t.id),
                "taskname": str(t.taskname),
                "task_type": str(getattr(t, "task_type", "") or ""),
                "account_name": t.account_name,
                "savepath": t.savepath,
                "enabled": bool(getattr(t, "enabled", True)),
                "shareurl": (t.shareurl or "")[:120],
            }
            for t in rows[:50]
        ],
    }


def _tool_run_drama_task(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.extensions.runtime.task_executor import TaskExecutor
    from app.services import audit
    from app.services.tasks import get_task

    task_id = int(args.get("task_id") or 0)
    task = get_task(db, task_id)
    keep_tree = str(getattr(task, "task_type", "") or "") == "drama"
    db.commit()
    with SessionLocal() as exec_db:
        execution = TaskExecutor(exec_db).run_task(
            task,
            keep_runtime_tree=keep_tree,
            repair_banned_after=True,
            audit_actor=current.user,
            audit_source=audit.SOURCE_MANUAL,
        )
        return {
            "ok": True,
            "task_id": task_id,
            "taskname": str(task.taskname),
            "execution_id": int(getattr(execution, "id", 0) or 0),
            "status": str(getattr(execution, "status", "") or ""),
            "summary": str(getattr(execution, "summary", "") or ""),
        }


def _tool_search_cloud_resources(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.resource_search import fetch_task_suggestions

    keyword = str(args.get("keyword") or "").strip()
    if not keyword:
        return {"ok": False, "error": "keyword 不能为空"}
    drive_types = args.get("drive_types")
    limit = max(1, min(15, int(args.get("limit") or 8)))
    items, _from_cache, notice = fetch_task_suggestions(
        db,
        keyword,
        0,
        drive_types=drive_types if isinstance(drive_types, list) else None,
    )
    items_list = list(items or [])
    return {
        "ok": True,
        "keyword": keyword,
        "total": len(items_list),
        "notice": notice,
        "items": [
            {
                "title": it.get("title") or it.get("name"),
                "drive_type": it.get("drive_type"),
                "url": it.get("url") or it.get("shareurl"),
                "source": it.get("source"),
            }
            for it in items_list[:limit]
        ],
    }


def _tool_list_workflows(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    rows = db.execute(select(Workflow).order_by(Workflow.id.asc())).scalars().all()
    return {
        "ok": True,
        "workflows": [
            {
                "id": int(w.id),
                "name": str(w.name),
                "enabled": bool(w.enabled),
                "trigger_type": str(w.trigger_type),
                "crontab": w.crontab,
                "last_status": getattr(w, "last_status", None),
            }
            for w in rows
        ],
    }


def _tool_run_workflow_now(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.workflows import engine as wf_engine

    workflow_id = int(args.get("workflow_id") or 0)
    wf = db.get(Workflow, workflow_id)
    if wf is None:
        return {"ok": False, "error": f"工作流 #{workflow_id} 不存在"}
    db.commit()
    run = wf_engine.run_workflow(db, wf, trigger_source="ai_agent")
    return {
        "ok": True,
        "workflow_id": workflow_id,
        "workflow_name": str(wf.name),
        "run_id": int(getattr(run, "id", 0) or 0),
        "status": str(getattr(run, "status", "") or ""),
        "summary": str(getattr(run, "summary", "") or ""),
    }


def _tool_manage_subreq_requests(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.models.subreq import SubreqRequest
    from app.services import subreq as subreq_service

    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        status = str(args.get("status") or "").strip() or None
        listing = subreq_service.list_subreqs(db, status=status, page=1, page_size=20)
        raw_items = list(listing.get("items") or [])
        return {
            "ok": True,
            "settings": subreq_service.get_subreq_settings(db),
            "total": int(listing.get("total") or len(raw_items)),
            "items": [
                {
                    "id": int(r.get("id") if isinstance(r, dict) else r.id),
                    "title": r.get("title") if isinstance(r, dict) else r.title,
                    "media_type": r.get("media_type") if isinstance(r, dict) else r.media_type,
                    "year": r.get("year") if isinstance(r, dict) else r.year,
                    "season": r.get("season") if isinstance(r, dict) else r.season,
                    "channel": r.get("channel") if isinstance(r, dict) else r.channel,
                    "status": r.get("status") if isinstance(r, dict) else r.status,
                    "linked_task_id": r.get("linked_task_id") if isinstance(r, dict) else r.linked_task_id,
                }
                for r in raw_items
            ],
        }
    req_id = int(args.get("request_id") or 0)
    if not req_id:
        return {"ok": False, "error": "request_id 不能为空"}
    row = db.get(SubreqRequest, req_id)
    if row is None:
        return {"ok": False, "error": f"求片请求 #{req_id} 不存在"}
    if action == "approve":
        item = subreq_service.approve_subreq(
            db,
            row,
            actor_user_id=int(getattr(current.user, "id", 0) or 0),
            account=str(args.get("account_name") or "").strip() or None,
        )
        db.commit()
        return {"ok": True, "action": "approved", "request_id": int(item.id), "linked_task_id": getattr(item, "linked_task_id", None)}
    if action == "reject":
        item = subreq_service.reject_subreq(
            db,
            row,
            actor_user_id=int(getattr(current.user, "id", 0) or 0),
            reason=str(args.get("reason") or "AI 助手按指令拒绝"),
        )
        db.commit()
        return {"ok": True, "action": "rejected", "request_id": int(item.id)}
    return {"ok": False, "error": f"不支持的 action: {action}（可选 list / approve / reject）"}


# =============================================================================
# 4. 系统概览、网盘浏览、日志排查、系统自检与安全删除
# =============================================================================


def _tool_get_system_overview(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.core.version import APP_VERSION
    from app.services import operation_logs

    accounts = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
    running = operation_logs.list_running_operations(db)
    summary = operation_logs.get_operation_logs_summary(db, hours=24)
    return {
        "ok": True,
        "version": APP_VERSION,
        "accounts": [
            {
                "id": int(a.id),
                "name": str(a.name),
                "drive_type": str(a.drive_type),
                "enabled": bool(a.enabled),
                "runtime_status": str(a.runtime_status),
                "last_error": a.last_error,
            }
            for a in accounts
        ],
        "running_operations": running,
        "oplogs_24h": summary,
    }


def _tool_browse_drive_files(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.schemas.task_browse import DriveBrowseIn
    from app.services.drive_browse import browse_drive_directory

    account_name = str(args.get("account_name") or "").strip()
    path = str(args.get("path") or "/").strip() or "/"
    if not account_name:
        rows = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
        return {
            "ok": True,
            "accounts": [
                {"id": int(a.id), "name": a.name, "drive_type": a.drive_type, "runtime_status": a.runtime_status}
                for a in rows
            ],
        }
    max_items = max(1, min(100, int(args.get("page_size") or 50)))
    out = browse_drive_directory(
        db,
        DriveBrowseIn(
            account_name=account_name,
            dir_path=path,
            max_items=max_items,
        ),
    )
    base = out.dir_path.rstrip("/")
    return {
        "ok": True,
        "account_name": out.account_name,
        "path": out.dir_path,
        "exists": bool(out.exists),
        "total": len(out.items or []),
        "items": [
            {
                "name": it.name,
                "path": f"{base}/{it.name}" if base else f"/{it.name}",
                "is_dir": bool(it.is_dir),
                "size": it.size,
                "fid": it.fid,
            }
            for it in (out.items or [])[:max_items]
        ],
    }


def _tool_query_operation_logs(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import operation_logs

    status = str(args.get("status") or "").strip() or None
    module = str(args.get("module") or "").strip() or None
    action = str(args.get("action") or "").strip() or None
    target_id = str(args.get("target_id") or "").strip() or None
    q = str(args.get("q") or "").strip() or None
    hours = int(args["hours"]) if args.get("hours") is not None else None
    limit = max(1, min(50, int(args.get("limit") or 15)))
    res = operation_logs.list_operation_logs(
        db,
        status=status,
        module=module,
        action=action,
        target_id=target_id,
        q=q,
        hours=hours,
        page=1,
        page_size=limit,
    )
    rows = list(res.get("items") or []) if isinstance(res, dict) else []
    total = int(res.get("total") or len(rows)) if isinstance(res, dict) else len(rows)
    items_out: list[dict[str, Any]] = []
    for r in rows:
        if isinstance(r, dict):
            items_out.append({
                "id": r.get("id"),
                "module": r.get("module"),
                "action": r.get("action"),
                "target_id": r.get("target_id"),
                "target_name": r.get("target_name"),
                "status": r.get("status"),
                "summary": r.get("summary"),
                "error_message": r.get("error_message"),
                "started_at": r.get("started_at"),
            })
        else:
            items_out.append({
                "id": int(r.id),
                "module": r.module,
                "action": r.action,
                "target_id": getattr(r, "target_id", None),
                "target_name": getattr(r, "target_name", None),
                "status": r.status,
                "summary": r.summary,
                "error_message": getattr(r, "error_message", None),
                "started_at": r.started_at.isoformat() + "Z" if getattr(r, "started_at", None) else None,
            })
    return {
        "ok": True,
        "total": total,
        "items": items_out,
    }


def _resolve_drive_account_for_agent(
    db: Session,
    *,
    account_id: Any = None,
    account_name: str = "",
) -> DriveAccount | None:
    if account_id is not None and str(account_id).strip().isdigit():
        found = db.get(DriveAccount, int(str(account_id).strip()))
        if found is not None:
            return found
    clean_name = str(account_name or "").strip()
    if clean_name:
        exact = db.execute(select(DriveAccount).where(DriveAccount.name == clean_name)).scalars().first()
        if exact is not None:
            return exact
        # 宽松匹配（如用户只说“移动”或“夸克”）
        all_rows = list(db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all())
        low = clean_name.lower()
        for row in all_rows:
            if low in str(row.name or "").lower() or low == str(row.drive_type or "").lower():
                return row
    return None


def _tool_query_drive_account_logs(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import operation_logs

    account_name = str(args.get("account_name") or "").strip()
    account_id = args.get("account_id")
    action = str(args.get("action") or "").strip() or None
    status = str(args.get("status") or "").strip() or None
    hours = int(args["hours"]) if args.get("hours") is not None else None
    limit = max(1, min(50, int(args.get("limit") or 20)))

    target_account: DriveAccount | None = None
    target_id: str | None = None
    q: str | None = None
    if account_id is not None or account_name:
        target_account = _resolve_drive_account_for_agent(db, account_id=account_id, account_name=account_name)
        if target_account is not None:
            target_id = str(target_account.id)
        elif account_name:
            q = account_name
        else:
            return {"ok": False, "error": f"未找到指定的网盘账号（account_id={account_id}）"}

    res = operation_logs.list_operation_logs(
        db,
        module="drive_account",
        action=action,
        status=status,
        target_id=target_id,
        q=q,
        hours=hours,
        page=1,
        page_size=limit,
    )
    rows = list(res.get("items") or []) if isinstance(res, dict) else []
    items_out: list[dict[str, Any]] = []
    for r in rows:
        detail_obj = None
        raw_detail = getattr(r, "detail_json", None)
        if raw_detail:
            try:
                detail_obj = json.loads(raw_detail)
            except Exception as exc:
                logger.debug("parse drive_account log detail failed id=%s err=%s", getattr(r, "id", None), exc)
        items_out.append({
            "id": int(r.id),
            "action": r.action,
            "status": r.status,
            "trigger": r.trigger,
            "account_id": r.target_id,
            "account_name": r.target_name,
            "summary": r.summary,
            "error_message": r.error_message,
            "detail": detail_obj,
            "started_at": r.started_at.isoformat() + "Z" if getattr(r, "started_at", None) else None,
        })

    out: dict[str, Any] = {
        "ok": True,
        "total": int(res.get("total") or len(items_out)),
        "items": items_out,
    }
    if target_account is not None:
        out["account"] = {
            "id": int(target_account.id),
            "name": target_account.name,
            "drive_type": target_account.drive_type,
            "enabled": bool(target_account.enabled),
            "is_default": bool(target_account.is_default),
            "runtime_status": target_account.runtime_status,
            "last_error": target_account.last_error,
            "probe_fail_count": int(target_account.probe_fail_count or 0),
        }
    return out


def _tool_manage_drive_account(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.core.errors import ApiError
    from app.services import audit
    from app.services.drive_account_lsdir_scan import rebuild_drive_account_lsdir_cache_for_current_302_path
    from app.services.drive_accounts import (
        probe_drive_account,
        set_default_drive_account,
        set_drive_account_enabled,
        sign_in_drive_account,
        write_drive_account_log,
    )

    op = str(args.get("operation") or "").strip().lower()
    if op not in {"probe", "sign_in", "enable", "disable", "set_default", "refresh_cache"}:
        return {"ok": False, "error": f"不支持的操作类型：{op}（支持 probe / sign_in / enable / disable / set_default / refresh_cache）"}

    account = _resolve_drive_account_for_agent(
        db,
        account_id=args.get("account_id"),
        account_name=str(args.get("account_name") or "").strip(),
    )
    if account is None:
        return {"ok": False, "error": "未找到匹配的网盘账号，请先调用 browse_drive_files 查看账号名称与 ID"}

    aid = int(account.id)
    aname = str(account.name)
    atype = str(account.drive_type)

    try:
        if op == "probe":
            updated = probe_drive_account(db, aid)
            return {
                "ok": updated.runtime_status == "active",
                "operation": "probe",
                "account_id": aid,
                "account_name": aname,
                "drive_type": atype,
                "runtime_status": updated.runtime_status,
                "enabled": bool(updated.enabled),
                "last_error": updated.last_error,
            }
        if op == "sign_in":
            res = sign_in_drive_account(db, aid, trigger="ai_agent")
            return {
                "ok": bool(res.get("ok", True)),
                "operation": "sign_in",
                "account_id": aid,
                "account_name": aname,
                "drive_type": atype,
                "message": res.get("message"),
                "reward": res.get("reward"),
                "summary": (res.get("raw") or {}).get("summary_message") if isinstance(res.get("raw"), dict) else None,
            }
        if op in {"enable", "disable"}:
            enabled_val = op == "enable"
            set_drive_account_enabled(db, aid, enabled_val)
            audit.write_audit_log(
                db,
                actor_user_id=int(current.user.id),
                action="ai_agent.drive_account.status",
                target_type="drive_account",
                target_id=str(aid),
                success=True,
                detail=f"name={aname} enabled={enabled_val}",
            )
            db.commit()
            return {"ok": True, "operation": op, "account_id": aid, "account_name": aname, "enabled": enabled_val}
        if op == "set_default":
            set_default_drive_account(db, aid)
            audit.write_audit_log(
                db,
                actor_user_id=int(current.user.id),
                action="ai_agent.drive_account.default",
                target_type="drive_account",
                target_id=str(aid),
                success=True,
                detail=f"name={aname} drive_type={atype}",
            )
            db.commit()
            return {"ok": True, "operation": op, "account_id": aid, "account_name": aname, "is_default": True}
        # refresh_cache
        rebuild = rebuild_drive_account_lsdir_cache_for_current_302_path(aid, source="ai_agent", rebuild_dynamic=True)
        queued = bool(rebuild.get("queued") or rebuild.get("static_queued"))
        write_drive_account_log(
            action="refresh_cache",
            status="success" if queued else "skipped",
            account_id=aid,
            account_name=aname,
            drive_type=atype,
            stage="lsdir_cache",
            trigger="ai_agent",
            summary_override=(
                f"[{atype}] {aname} 目录缓存刷新已入队（AI 智能体触发）"
                if queued
                else f"[{atype}] {aname} 目录缓存刷新已跳过：{rebuild.get('reason') or '无需重建'}"
            ),
            extra=rebuild,
        )
        return {"ok": True, "operation": op, "account_id": aid, "account_name": aname, "result": rebuild}
    except ApiError as ae:
        return {"ok": False, "operation": op, "account_id": aid, "account_name": aname, "error_code": ae.code, "error": ae.message}
    except Exception as exc:
        return {"ok": False, "operation": op, "account_id": aid, "account_name": aname, "error": str(exc)[:240]}


def _tool_run_system_selfcheck(_db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.selfcheck import runner as sc_runner

    if bool(args.get("start_new", False)):
        res = sc_runner.start_selfcheck_job()
        return {"ok": True, "started": True, "job": res}
    jobs = sc_runner.list_selfcheck_jobs(limit=5)
    return {"ok": True, "jobs": jobs}


def _tool_delete_library_media(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.library_delete import delete_work

    work_path = str(args.get("work_path") or "").strip()
    if not work_path:
        return {"ok": False, "error": "work_path 不能为空"}
    res = delete_work(
        db,
        work_path=work_path,
        account_name=str(args.get("account_name") or "").strip(),
        dry_run=bool(args.get("dry_run", True)),
        permanent=bool(args.get("permanent", False)),
        deleted_by=f"ai_agent:{getattr(current.user, 'username', '')}",
        trigger="ai_agent",
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}


# =============================================================================
# 5. 通知渠道与企业微信双向智能体配置及连通性测试
# =============================================================================


def _tool_get_notification_config(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services.notifications.settings import get_runtime_notification_config, mask_notification_config

    raw = get_runtime_notification_config(db)
    masked = mask_notification_config(raw)
    channel_enabled = raw.get("__channel_enabled") if isinstance(raw.get("__channel_enabled"), dict) else {}
    event_enabled = raw.get("__event_enabled") if isinstance(raw.get("__event_enabled"), dict) else {}
    configured_keys = [
        k for k, v in raw.items()
        if not str(k).startswith("__") and str(v or "").strip()
    ]
    return {
        "ok": True,
        "configured_keys": sorted(configured_keys),
        "channel_enabled": channel_enabled,
        "event_enabled": event_enabled,
        "config_masked": masked,
    }


def _tool_update_notification_config(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.extensions.runtime.telegram_bot_manager import telegram_bot_manager
    from app.services import audit
    from app.services.notifications.settings import (
        get_runtime_notification_config,
        mask_notification_config,
        update_notification_setting,
    )

    existing = get_runtime_notification_config(db)
    merged = dict(existing)
    updates = args.get("updates")
    changed_keys: list[str] = []
    if isinstance(updates, dict):
        for k, v in updates.items():
            key_name = str(k or "").strip()
            if not key_name or key_name.startswith("__"):
                continue
            merged[key_name] = "" if v is None else str(v).strip()
            changed_keys.append(key_name)

    ch_map = args.get("channel_enabled")
    if isinstance(ch_map, dict):
        cur_ch = dict(merged.get("__channel_enabled") or {}) if isinstance(merged.get("__channel_enabled"), dict) else {}
        for ck, cv in ch_map.items():
            ck_clean = str(ck or "").strip()
            if ck_clean:
                cur_ch[ck_clean] = bool(cv)
                changed_keys.append(f"channel:{ck_clean}")
        merged["__channel_enabled"] = cur_ch

    ev_map = args.get("event_enabled")
    if isinstance(ev_map, dict):
        cur_ev = dict(merged.get("__event_enabled") or {}) if isinstance(merged.get("__event_enabled"), dict) else {}
        for ek, ev in ev_map.items():
            ek_clean = str(ek or "").strip()
            if ek_clean:
                cur_ev[ek_clean] = bool(ev)
                changed_keys.append(f"event:{ek_clean}")
        merged["__event_enabled"] = cur_ev

    if not changed_keys:
        return {"ok": False, "error": "未提供任何要更新的通知配置项（请传 updates / channel_enabled / event_enabled）"}

    update_notification_setting(db, config=merged)
    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action="ai_agent.notifications.update",
        target_type="notification_settings",
        target_id="default",
        success=True,
        detail=f"keys={','.join(sorted(set(changed_keys)))[:240]}",
    )
    db.commit()

    if any(k.startswith("TG_") or k == "channel:telegram" for k in changed_keys):
        try:
            telegram_bot_manager.reload()
        except Exception as exc:
            logger.debug("ai_agent reload telegram_bot_manager skipped: %s", exc)

    fresh = get_runtime_notification_config(db)
    return {
        "ok": True,
        "updated_keys": sorted(set(changed_keys)),
        "config_masked": mask_notification_config(fresh),
        "message": f"已更新通知配置（{len(set(changed_keys))} 项），敏感密钥已自动脱敏保护。",
    }


def _tool_test_notification_channel(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.core.outbound import load_outbound_proxy_config
    from app.services.notifications.sender import send_test
    from app.services.notifications.settings import get_runtime_notification_config

    load_outbound_proxy_config(db)
    cfg = get_runtime_notification_config(db)
    raw_channels = args.get("channels")
    channels: list[str] | None = None
    if isinstance(raw_channels, list):
        cleaned = [str(x or "").strip() for x in raw_channels if str(x or "").strip()]
        channels = cleaned or None
    elif isinstance(raw_channels, str) and raw_channels.strip():
        channels = [x.strip() for x in raw_channels.split(",") if x.strip()] or None
    title = str(args.get("title") or "cloudautostrm AI 智能体通知测试").strip()[:120]
    content = str(args.get("content") or "这是一条由 cloudautostrm AI 智能体发出的通知渠道连通性测试消息。").strip()[:500]
    results = send_test(title, content, config=cfg, channels=channels)
    ok_cnt = sum(1 for r in results if isinstance(r, dict) and r.get("ok"))
    return {
        "ok": ok_cnt > 0,
        "sent_count": len(results),
        "success_count": ok_cnt,
        "results": results,
    }


def _tool_get_wecom_agent_config(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services import wecom_agent

    cfg = wecom_agent.load_wecom_agent_config(db)
    return {"ok": True, "config": wecom_agent.mask_wecom_agent_config(cfg)}


def _tool_update_wecom_agent_config(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import audit, wecom_agent

    allowed_fields = (
        "enabled",
        "corp_id",
        "agent_id",
        "corp_secret",
        "token",
        "encoding_aes_key",
        "api_origin",
        "allowed_users",
        "allow_all_users",
        "default_touser",
        "auto_save_links",
    )
    payload = {k: args[k] for k in allowed_fields if k in args and args[k] is not None}
    if not payload:
        return {"ok": False, "error": "未提供任何企业微信双向智能体配置字段"}
    saved = wecom_agent.save_wecom_agent_config(db, payload)
    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action="ai_agent.wecom.update",
        target_type="wecom_agent_config",
        target_id="wecom_agent_config",
        success=True,
        detail=f"fields={','.join(sorted(payload.keys()))[:240]}",
    )
    db.commit()
    return {
        "ok": True,
        "updated_fields": sorted(payload.keys()),
        "config": wecom_agent.mask_wecom_agent_config(saved),
        "message": "已保存企业微信双向智能体配置（Secret/Token/EncodingAESKey 已加密存储），请确认企微后台回调地址为 https://<你的公网域名>/api/inbound/wecom。",
    }


def _tool_test_wecom_agent_connection(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import wecom_agent

    to_user = str(args.get("to_user") or "").strip() or None
    return wecom_agent.test_wecom_agent_send(db, to_user=to_user)


def _summarize_notify_update(args: dict[str, Any]) -> tuple[str, str]:
    keys: list[str] = []
    if isinstance(args.get("updates"), dict):
        keys.extend(str(k) for k in args["updates"].keys())
    if isinstance(args.get("channel_enabled"), dict):
        keys.extend(f"启停:{k}={bool(v)}" for k, v in args["channel_enabled"].items())
    if isinstance(args.get("event_enabled"), dict):
        keys.extend(f"事件:{k}={bool(v)}" for k, v in args["event_enabled"].items())
    preview = "、".join(keys[:12]) if keys else "（空）"
    return "更新通知渠道配置", f"将更新以下通知配置项（敏感密钥已脱敏不展示）：{preview}"


def _summarize_wecom_update(args: dict[str, Any]) -> tuple[str, str]:
    secret_keys = {"corp_secret", "token", "encoding_aes_key"}
    parts: list[str] = []
    for k, v in (args or {}).items():
        if v is None:
            continue
        if k in secret_keys:
            parts.append(f"{k}=***")
        else:
            parts.append(f"{k}={v}")
    return "更新企业微信双向智能体配置", f"将保存以下字段（密钥已脱敏）：{', '.join(parts[:12])}"


# =============================================================================
# 工具注册表（共 30 项）
# =============================================================================


def _build_registry() -> list[AgentToolSpec]:
    return [
        # --- A. 媒体库整理、刮削 NFO、重命名与库内重整 ---
        AgentToolSpec(
            name="list_monitor_organize",
            category="organize",
            category_label="整理与刮削",
            label="查看监控源与整理任务",
            description="列出所有监控源、整理任务配置以及当前综艺集号策略（只读）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={"type": "object", "properties": {}},
            handler=_tool_list_monitor_organize,
        ),
        AgentToolSpec(
            name="identify_media_filename",
            category="organize",
            category_label="整理与刮削",
            label="测试媒体文件名识别",
            description="用规则 + TMDB + AI 识别单条视频文件名，返回作品名、季/集号与规范命名建议（只读）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={
                "type": "object",
                "properties": {
                    "file_name": {"type": "string", "description": "视频文件名，例如 后会友期.20260501.上.mp4"},
                    "parent_rel": {"type": "string", "description": "可选父目录相对路径"},
                    "media_type": {"type": "string", "enum": ["tv", "movie"], "description": "可选媒体类型提示"},
                },
                "required": ["file_name"],
            },
            handler=_tool_identify_media_filename,
        ),
        AgentToolSpec(
            name="run_monitor_organize_task",
            category="organize",
            category_label="整理与刮削",
            label="执行监控整理（识别/重命名/归档）",
            description="运行指定监控整理任务。dry_run=true 为只读预览（plan），dry_run=false 为真实重命名与移动归档（apply）。",
            default_risk="medium",
            required_permission=TASK_RUN,
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "description": "监控整理任务 ID"},
                    "dry_run": {"type": "boolean", "description": "true=仅预览计划（只读），false=真实应用整理", "default": True},
                },
                "required": ["task_id"],
            },
            handler=_tool_run_monitor_organize_task,
            risk_resolver=lambda a: "read" if bool(a.get("dry_run", True)) else "medium",
            summary_builder=lambda a: (
                f"应用监控整理任务 #{a.get('task_id')}",
                f"将对监控整理任务 #{a.get('task_id')} 执行真实重命名与移动归档（mode=apply）。",
            ),
        ),
        AgentToolSpec(
            name="preview_library_repair",
            category="organize",
            category_label="整理与刮削",
            label="预览库内重命名与重整计划",
            description="扫描指定网盘媒体库目录，按可选开关组合生成重命名/移动位置（可指定 target_dir）/定向重刮削预览计划（只读，返回 plan_id）。建议在 apply_library_repair 前先调用。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string", "default": "/媒体库", "description": "媒体库根目录"},
                    "scope": {"type": "string", "description": "可选子目录范围，如 /媒体库/电视剧/韩剧"},
                    "account_name": {"type": "string", "description": "网盘账号名，如 夸克 / 电信网盘"},
                    "include_variety": {"type": "boolean", "default": False, "description": "是否包含综艺目录"},
                    "do_rename": {"type": "boolean", "default": True, "description": "是否执行规范重命名"},
                    "do_move": {"type": "boolean", "default": True, "description": "是否执行移动位置"},
                    "target_dir": {"type": "string", "description": "可选自定义移动目标目录（留空则按标准媒体库目录归档）"},
                    "do_scrape": {"type": "boolean", "default": False, "description": "是否在执行阶段对该目录触发定向重刮削（NFO+海报）"},
                    "scrape_overwrite": {"type": "boolean", "default": True, "description": "定向重刮削时是否覆盖已有 NFO/海报"},
                    "max_items": {"type": "integer", "default": 100, "description": "最大扫描文件数"},
                },
            },
            handler=_tool_preview_library_repair,
        ),
        AgentToolSpec(
            name="apply_library_repair",
            category="organize",
            category_label="整理与刮削",
            label="执行库内重命名与重整",
            description="按 preview_library_repair 返回的 plan_id 执行网盘文件重命名/移动位置，并可选重建 STRM、定向重刮削（NFO+海报）与刷新 Emby/媒体库。",
            default_risk="medium",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "plan_id": {"type": "integer", "description": "preview_library_repair 返回的计划 ID"},
                    "root": {"type": "string", "default": "/媒体库"},
                    "account_name": {"type": "string", "description": "网盘账号名"},
                    "target_dir": {"type": "string", "description": "可选自定义移动目标目录（默认继承预览批次设置）"},
                    "cleanup_empty_dirs": {"type": "boolean", "default": False},
                    "refresh_strm": {"type": "boolean", "default": True},
                    "do_scrape": {"type": "boolean", "description": "是否定向重刮削受影响视频（默认继承预览批次设置）"},
                    "scrape_overwrite": {"type": "boolean", "description": "重刮削是否覆盖已有 NFO/海报"},
                    "download_images": {"type": "boolean", "default": True},
                    "refresh_emby": {"type": "boolean", "default": False},
                },
                "required": ["plan_id"],
            },
            handler=_tool_apply_library_repair,
            summary_builder=lambda a: (
                f"应用库内重整与定向重刮削（plan #{a.get('plan_id')}）",
                f"将按预览批次 #{a.get('plan_id')} 对 {a.get('account_name') or '默认账号'} 的 {a.get('root') or '/媒体库'} 执行重命名/移动/定向重刮削。",
            ),
        ),
        AgentToolSpec(
            name="renumber_variety_library",
            category="organize",
            category_label="整理与刮削",
            label="综艺存量库一键重编号",
            description="按综艺期号/版本对存量剧集重新编号（默认 strategy='slot' 生成 Emby 稳定槽位 S01E0301/0310/0330/0340，也可传 'sequential' 连续重编），并支持 extra_policy 把加更/衍生版归入 Season 00 或排除跳过。dry_run=true 为只读预览，dry_run=false 为真实网盘改名/移动。",
            default_risk="medium",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string", "default": "/媒体库", "description": "待重编号目录"},
                    "account_name": {"type": "string", "description": "可选网盘账号名"},
                    "strategy": {"type": "string", "enum": ["slot", "sequential"], "default": "slot", "description": "重编策略：slot=Emby 槽位编号（推荐），sequential=连续编号"},
                    "extra_policy": {
                        "type": "string",
                        "enum": ["same_season", "season00", "exclude"],
                        "default": "same_season",
                        "description": "加更/花絮/衍生版处理策略：same_season=同季保留，season00=归入 Season 00 特别篇，exclude=排除跳过不改名",
                    },
                    "extra_keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选自定义加更/衍生版识别关键词（追加到内置词表）",
                    },
                    "dry_run": {"type": "boolean", "default": True, "description": "true=只读预览，false=真实重命名/移动"},
                },
            },
            handler=_tool_renumber_variety_library,
            risk_resolver=lambda a: "read" if bool(a.get("dry_run", True)) else "medium",
            summary_builder=lambda a: (
                f"执行综艺库重编号：{a.get('root') or '/媒体库'}",
                f"将对账号 {a.get('account_name') or '默认账号'} 目录 {a.get('root') or '/媒体库'} 按 strategy={a.get('strategy') or 'slot'} / extra_policy={a.get('extra_policy') or 'same_season'} 执行真实重编号。",
            ),
        ),
        AgentToolSpec(
            name="scrape_strm_nfo",
            category="organize",
            category_label="整理与刮削",
            label="媒体库 NFO 与海报元数据刮削",
            description="查看 NFO 刮削统计与进度（action=status）、刷新 STRM 刮削索引（action=refresh_index），或触发 NFO/海报刮削（action=run）。",
            default_risk="medium",
            required_permission=TASK_RUN,
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["status", "refresh_index", "run"], "default": "status"},
                    "dir_prefix": {"type": "string", "description": "可选目录前缀过滤，如 电视剧/韩剧"},
                    "mode": {"type": "string", "enum": ["missing", "all"], "default": "missing", "description": "missing=仅补缺，all=全量重刮"},
                    "only_missing_nfo": {"type": "boolean", "default": False},
                    "download_images": {"type": "boolean", "default": True},
                    "download_episode_thumbs": {"type": "boolean", "default": True},
                },
                "required": ["action"],
            },
            handler=_tool_scrape_strm_nfo,
            risk_resolver=lambda a: "read" if str(a.get("action") or "status").lower() == "status" else "medium",
            summary_builder=lambda a: (
                f"执行媒体库刮削（{a.get('action')}）",
                f"将对 {a.get('dir_prefix') or '全媒体库'} 执行 NFO/海报刮削（mode={a.get('mode') or 'missing'}）。",
            ),
        ),
        # --- B. STRM / 302 / 对账 / 跨盘搬运 / Emby ---
        AgentToolSpec(
            name="check_strm_and_emby_health",
            category="strm_playback",
            category_label="STRM 与 302 播放",
            label="STRM 巡检、三方对账与 Emby 漂移检查",
            description="一站式只读巡检：检查所有 .strm 健康度、孤儿对账、网盘缓存/STRM/Emby 三方对账、Emby 漂移及 /dl2 旁路统计。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={"type": "object", "properties": {}},
            handler=_tool_check_strm_and_emby_health,
        ),
        AgentToolSpec(
            name="sync_strm_files",
            category="strm_playback",
            category_label="STRM 与 302 播放",
            label="同步生成 STRM 文件",
            description="全量或增量重建 .strm 文件，可选先刷新网盘缓存及清理孤儿 .strm。",
            default_risk="medium",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["full", "incremental"], "default": "full"},
                    "prune_orphans": {"type": "boolean", "default": False, "description": "是否清理磁盘孤儿 .strm"},
                    "refresh_first": {"type": "boolean", "default": False, "description": "同步前是否先刷新缓存"},
                },
            },
            handler=_tool_sync_strm_files,
            summary_builder=lambda a: (
                f"同步生成 STRM（{a.get('mode') or 'full'}）",
                f"将触发 STRM 同步，prune_orphans={bool(a.get('prune_orphans', False))}，refresh_first={bool(a.get('refresh_first', False))}。",
            ),
        ),
        AgentToolSpec(
            name="refresh_drive_lsdir_cache",
            category="strm_playback",
            category_label="STRM 与 302 播放",
            label="刷新网盘目录缓存",
            description="刷新指定网盘账号的目录缓存（传 savepath 时定向递归刷新该目录，不传则全量排队刷新）。",
            default_risk="medium",
            required_permission=DRIVE_ACCOUNT_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "account_name": {"type": "string", "description": "网盘账号名，如 夸克 / 电信网盘"},
                    "account_id": {"type": "integer", "description": "可选网盘账号 ID"},
                    "savepath": {"type": "string", "description": "可选定向刷新目录路径，如 /媒体库/电视剧/韩剧/冬季 (2026)"},
                    "trigger_strm": {"type": "boolean", "default": True},
                },
            },
            handler=_tool_refresh_drive_lsdir_cache,
            summary_builder=lambda a: (
                f"刷新网盘缓存：{a.get('account_name') or a.get('account_id')}",
                f"将刷新账号 {a.get('account_name') or a.get('account_id')} 的目录缓存（路径：{a.get('savepath') or '全量'}）。",
            ),
        ),
        AgentToolSpec(
            name="refresh_emby_media_targets",
            category="strm_playback",
            category_label="STRM 与 302 播放",
            label="刷新 Emby / 外部媒体库",
            description="触发已启用的外部媒体库目标（如 Emby 小猫影视）执行入库刷新。",
            default_risk="medium",
            required_permission=TASK_RUN,
            parameters={
                "type": "object",
                "properties": {
                    "target_name": {"type": "string", "description": "可选目标名，不传则刷新全部已启用目标"},
                },
            },
            handler=_tool_refresh_emby_media_targets,
            summary_builder=lambda a: (
                f"刷新外部媒体库：{a.get('target_name') or '全部已启用目标'}",
                "将向外部媒体服务器发送入库刷新请求。",
            ),
        ),
        AgentToolSpec(
            name="list_migrate_jobs",
            category="strm_playback",
            category_label="STRM 与 302 播放",
            label="查看跨盘搬运任务",
            description="查询最近跨盘搬运（如夸克→天翼）的任务列表、进度、字节数与报错（只读）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 10},
                },
            },
            handler=_tool_list_migrate_jobs,
        ),
        AgentToolSpec(
            name="migrate_library_work",
            category="strm_playback",
            category_label="STRM 与 302 播放",
            label="跨盘搬运作品（如夸克→天翼）",
            description="将已入库作品跨网盘流式搬运（默认 native 自研直传天翼并自动切 /dl2/189/）。dry_run=true 为只读预检，dry_run=false 为正式搬运；若 delete_src=true 视为高危必须确认。",
            default_risk="medium",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "work_path": {"type": "string", "description": "作品目录路径，如 /媒体库/电视剧/韩剧/冬季 (2026)"},
                    "src_account_name": {"type": "string", "description": "源账号名，如 夸克"},
                    "dst_account_name": {"type": "string", "description": "目标账号名，如 电信网盘"},
                    "conflict_policy": {"type": "string", "enum": ["skip", "overwrite"], "default": "skip"},
                    "switch_strm": {"type": "boolean", "default": True},
                    "delete_src": {"type": "boolean", "default": False, "description": "搬完后是否软删源盘（默认 false）"},
                    "dry_run": {"type": "boolean", "default": True, "description": "true=只读预检，false=正式提交搬运"},
                },
                "required": ["work_path", "src_account_name", "dst_account_name"],
            },
            handler=_tool_migrate_library_work,
            risk_resolver=lambda a: (
                "read"
                if bool(a.get("dry_run", True))
                else ("high" if bool(a.get("delete_src", False)) else "medium")
            ),
            summary_builder=lambda a: (
                f"跨盘搬运：{a.get('work_path')}",
                f"从「{a.get('src_account_name')}」搬运至「{a.get('dst_account_name')}」（冲突策略={a.get('conflict_policy') or 'skip'}，删除源盘={bool(a.get('delete_src', False))}）。",
            ),
        ),
        # --- C. 追剧任务 / 资源搜索 / 工作流 / 订阅求片 ---
        AgentToolSpec(
            name="list_drama_tasks",
            category="tasks_workflow",
            category_label="任务与工作流",
            label="查看追剧与转存任务",
            description="列出所有追剧/转存任务的 ID、名称、所属网盘、保存目录与启用状态（只读）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={"type": "object", "properties": {}},
            handler=_tool_list_drama_tasks,
        ),
        AgentToolSpec(
            name="run_drama_task",
            category="tasks_workflow",
            category_label="任务与工作流",
            label="运行指定追剧转存任务",
            description="立即触发指定追剧/转存任务执行一轮转存。",
            default_risk="medium",
            required_permission=TASK_RUN,
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "description": "任务 ID"},
                },
                "required": ["task_id"],
            },
            handler=_tool_run_drama_task,
            summary_builder=lambda a: (
                f"运行追剧任务 #{a.get('task_id')}",
                f"将立即触发追剧/转存任务 #{a.get('task_id')} 执行一轮转存。",
            ),
        ),
        AgentToolSpec(
            name="search_cloud_resources",
            category="tasks_workflow",
            category_label="任务与工作流",
            label="搜索网盘影视资源",
            description="按片名关键词搜索夸克/天翼/115 等网盘分享资源（只读）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "搜索关键词/片名"},
                    "drive_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选网盘类型过滤，如 ['quark', 'cloud189']",
                    },
                    "limit": {"type": "integer", "default": 8},
                },
                "required": ["keyword"],
            },
            handler=_tool_search_cloud_resources,
        ),
        AgentToolSpec(
            name="list_workflows",
            category="tasks_workflow",
            category_label="任务与工作流",
            label="查看工作流列表",
            description="列出所有已配置的工作流编排及其 Cron 定时与启用状态（只读）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={"type": "object", "properties": {}},
            handler=_tool_list_workflows,
        ),
        AgentToolSpec(
            name="run_workflow_now",
            category="tasks_workflow",
            category_label="任务与工作流",
            label="手动触发工作流",
            description="立即执行指定工作流（如 整理 → 刷缓存 → 生成 STRM）。",
            default_risk="medium",
            required_permission=TASK_RUN,
            parameters={
                "type": "object",
                "properties": {
                    "workflow_id": {"type": "integer", "description": "工作流 ID"},
                },
                "required": ["workflow_id"],
            },
            handler=_tool_run_workflow_now,
            summary_builder=lambda a: (
                f"手动触发工作流 #{a.get('workflow_id')}",
                f"将立即运行工作流 #{a.get('workflow_id')} 的全部已启用步骤。",
            ),
        ),
        AgentToolSpec(
            name="manage_subreq_requests",
            category="tasks_workflow",
            category_label="任务与工作流",
            label="查看与审批订阅求片",
            description="查看求片请求队列（action=list），或审批通过自动建追剧任务（action=approve）/拒绝（action=reject）。",
            default_risk="medium",
            required_permission=SUBREQ_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "approve", "reject"], "default": "list"},
                    "status": {"type": "string", "enum": ["pending", "approved", "rejected"], "description": "list 时按状态筛选"},
                    "request_id": {"type": "integer", "description": "approve/reject 时的求片 ID"},
                    "account_name": {"type": "string", "description": "approve 时可选指定目标网盘账号"},
                    "reason": {"type": "string", "description": "reject 时的拒绝原因"},
                },
                "required": ["action"],
            },
            handler=_tool_manage_subreq_requests,
            risk_resolver=lambda a: "read" if str(a.get("action") or "list").lower() == "list" else "medium",
            summary_builder=lambda a: (
                f"处理订阅求片 #{a.get('request_id')}（{a.get('action')}）",
                f"将对订阅请求 #{a.get('request_id')} 执行 {a.get('action')} 操作。",
            ),
        ),
        # --- D. 系统概览、网盘浏览、日志排障、自检与安全删除 ---
        AgentToolSpec(
            name="get_system_overview",
            category="system_drive",
            category_label="系统与网盘运维",
            label="获取系统运行概览",
            description="查看当前版本、全部网盘账号在线态、正在运行的长任务与 24 小时运行日志统计（只读）。",
            default_risk="read",
            required_permission=None,
            parameters={"type": "object", "properties": {}},
            handler=_tool_get_system_overview,
        ),
        AgentToolSpec(
            name="browse_drive_files",
            category="system_drive",
            category_label="系统与网盘运维",
            label="浏览网盘账号与目录文件",
            description="列出网盘账号，或实时浏览指定账号某个目录下的子目录与文件（只读）。",
            default_risk="read",
            required_permission=DRIVE_ACCOUNT_READ,
            parameters={
                "type": "object",
                "properties": {
                    "account_name": {"type": "string", "description": "网盘账号名，不传则返回全部账号清单"},
                    "path": {"type": "string", "default": "/", "description": "要浏览的目录路径，如 /媒体库/电视剧"},
                    "page_size": {"type": "integer", "default": 50},
                },
            },
            handler=_tool_browse_drive_files,
        ),
        AgentToolSpec(
            name="query_operation_logs",
            category="system_drive",
            category_label="系统与网盘运维",
            label="查询运行与异常日志",
            description="按状态（failed/success/partial）、模块（含 drive_account / monitor_organize / notify / library_repair 等）、动作或关键词检索最近运行日志，用于排查错误根因（只读）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["failed", "success", "partial", "running", "skipped"]},
                    "module": {"type": "string", "description": "可选模块名，如 drive_account / monitor_organize / notify / library_repair / workflow"},
                    "action": {"type": "string", "description": "可选动作名，如 sign_in / probe / refresh_cache"},
                    "target_id": {"type": "string", "description": "可选目标对象 ID（如网盘账号 ID）"},
                    "q": {"type": "string", "description": "可选搜索关键词（匹配摘要/目标名/报错）"},
                    "hours": {"type": "integer", "description": "可选时间范围（小时），如 24 / 168"},
                    "limit": {"type": "integer", "default": 15},
                },
            },
            handler=_tool_query_operation_logs,
        ),
        AgentToolSpec(
            name="query_drive_account_logs",
            category="system_drive",
            category_label="系统与网盘运维",
            label="查询网盘账号日志",
            description="查看单个或全部网盘账号的专属运行日志（含账号签到、连通探测、目录缓存刷新、配置更新、启停、设默认、自动禁用与 302 冷却记录，全部已脱敏，只读）。",
            default_risk="read",
            required_permission=DRIVE_ACCOUNT_READ,
            parameters={
                "type": "object",
                "properties": {
                    "account_name": {"type": "string", "description": "可选网盘账号名（支持模糊或驱动名，如 移动 / 夸克）；留空查全部网盘账号日志"},
                    "account_id": {"type": "integer", "description": "可选网盘账号 ID（精确筛选）"},
                    "action": {
                        "type": "string",
                        "enum": ["sign_in", "probe", "refresh_cache", "create", "update", "rename", "set_status", "set_default", "delete", "auto_disable", "dl2_cooldown"],
                        "description": "可选按动作筛选",
                    },
                    "status": {"type": "string", "enum": ["success", "failed", "skipped"], "description": "可选按结果状态筛选"},
                    "hours": {"type": "integer", "description": "可选近 N 小时，如 24 / 72"},
                    "limit": {"type": "integer", "default": 20, "description": "返回条数（1–50）"},
                },
            },
            handler=_tool_query_drive_account_logs,
        ),
        AgentToolSpec(
            name="manage_drive_account",
            category="system_drive",
            category_label="系统与网盘运维",
            label="管理与运维网盘账号",
            description="对指定网盘账号执行运维操作：probe（连通探测）、sign_in（立即签到）、refresh_cache（刷新目录缓存）、enable（启用）、disable（禁用）、set_default（设为默认账号）；所有操作都会自动写入网盘账号日志。",
            default_risk="high",
            required_permission=DRIVE_ACCOUNT_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": ["probe", "sign_in", "refresh_cache", "enable", "disable", "set_default"],
                        "description": "操作类型：probe 探测连通、sign_in 签到、refresh_cache 刷目录缓存、enable 启用、disable 禁用、set_default 设为默认",
                    },
                    "account_name": {"type": "string", "description": "网盘账号名（如 移动 / 夸克）"},
                    "account_id": {"type": "integer", "description": "可选网盘账号 ID"},
                },
                "required": ["operation"],
            },
            handler=_tool_manage_drive_account,
            risk_resolver=lambda a: (
                "read"
                if str(a.get("operation") or "").strip().lower() in {"probe", "sign_in"}
                else ("medium" if str(a.get("operation") or "").strip().lower() == "refresh_cache" else "high")
            ),
            summary_builder=lambda a: (
                f"网盘账号运维：{a.get('operation')}（{a.get('account_name') or a.get('account_id')}）",
                f"将对网盘账号「{a.get('account_name') or a.get('account_id')}」执行 `{a.get('operation')}` 操作并记录账号日志。",
            ),
        ),
        AgentToolSpec(
            name="run_system_selfcheck",
            category="system_drive",
            category_label="系统与网盘运维",
            label="系统 11 项全量只读自检",
            description="查看最近一次系统自检结果，或触发新一轮 11 项全量只读自检（start_new=true）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={
                "type": "object",
                "properties": {
                    "start_new": {"type": "boolean", "default": False, "description": "true=启动新一轮自检，false=查看最近记录"},
                },
            },
            handler=_tool_run_system_selfcheck,
        ),
        AgentToolSpec(
            name="delete_library_media",
            category="system_drive",
            category_label="系统与网盘运维",
            label="安全删除媒体库作品或单集",
            description="五层联动删除（网盘软删/回收站 → 刷缓存 → STRM prune → sidecar 清理 → Emby 刷新）。dry_run=true 为只读预览；dry_run=false 为高危操作，系统强制要求人工点确认！",
            default_risk="high",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "work_path": {"type": "string", "description": "作品目录路径（至少2级）或单集视频文件路径（至少3级）"},
                    "account_name": {"type": "string", "description": "网盘账号名"},
                    "dry_run": {"type": "boolean", "default": True, "description": "强烈建议先设为 true 预览影响范围"},
                    "permanent": {"type": "boolean", "default": False, "description": "是否永久真删（默认 false 走回收站/软删隔离区）"},
                },
                "required": ["work_path"],
            },
            handler=_tool_delete_library_media,
            risk_resolver=lambda a: "read" if bool(a.get("dry_run", True)) else "high",
            summary_builder=lambda a: (
                f"{'永久删除' if a.get('permanent') else '安全删除'}：{a.get('work_path')}",
                f"将对账号「{a.get('account_name') or '默认账号'}」路径 `{a.get('work_path')}` 执行五层联动删除（permanent={bool(a.get('permanent', False))}）。请核对无误后再批准！",
            ),
        ),
        # --- 5. 通知渠道与企业微信双向智能体 ---
        AgentToolSpec(
            name="get_notification_config",
            category="notify_im",
            category_label="通知与 IM 渠道",
            label="查看通知渠道配置",
            description="只读查看已配置的通知推送渠道（企微机器人/企微应用/飞书/Telegram/Bark/SMTP 等）、启用状态与脱敏摘要，绝不返回明文密钥。",
            default_risk="read",
            required_permission=NOTIFY_READ,
            parameters={"type": "object", "properties": {}},
            handler=_tool_get_notification_config,
        ),
        AgentToolSpec(
            name="update_notification_config",
            category="notify_im",
            category_label="通知与 IM 渠道",
            label="更新通知渠道配置",
            description="更新推送通知配置项（如 QYWX_KEY 企微机器人支持裸 UUID 或完整 URL、QYWX_AM 企微应用 corpid,corpsecret,agentid,touser、QYWX_ORIGIN、FSKEY 飞书、TG_BOT_TOKEN、TG_USER_ID、BARK_PUSH）以及渠道/事件开关。自动执行 SSRF 校验并脱敏审计。",
            default_risk="high",
            required_permission=NOTIFY_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "updates": {
                        "type": "object",
                        "description": "要更新的通知配置键值对，如 {\"QYWX_KEY\": \"...\", \"QYWX_AM\": \"corpid,secret,agentid,touser\", \"FSKEY\": \"...\"}；设为空字符串可清空",
                    },
                    "channel_enabled": {
                        "type": "object",
                        "description": "渠道启停开关映射，如 {\"wecom_bot\": true, \"wecom_app\": true, \"feishu\": false, \"telegram\": true}",
                    },
                    "event_enabled": {
                        "type": "object",
                        "description": "通知事件开关映射，如 {\"transfer_success\": true, \"drama_update\": true}",
                    },
                },
            },
            handler=_tool_update_notification_config,
            summary_builder=_summarize_notify_update,
        ),
        AgentToolSpec(
            name="test_notification_channel",
            category="notify_im",
            category_label="通知与 IM 渠道",
            label="测试通知渠道推送",
            description="向指定或全部已配置通知渠道发送一条测试消息并验证连通性（支持 channels 如 [\"wecom_bot\"] / [\"wecom_app\"] / [\"feishu\"] / [\"telegram\"] / [\"bark\"]）。",
            default_risk="read",
            required_permission=NOTIFY_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "channels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "指定测试渠道列表（留空则测试全部已配置渠道），如 [\"wecom_bot\"]、[\"wecom_app\"]、[\"feishu\"]",
                    },
                    "title": {"type": "string", "description": "可选测试标题"},
                    "content": {"type": "string", "description": "可选测试内容"},
                },
            },
            handler=_tool_test_notification_channel,
        ),
        AgentToolSpec(
            name="get_wecom_agent_config",
            category="notify_im",
            category_label="通知与 IM 渠道",
            label="查看企业微信双向智能体配置",
            description="只读查看企业微信自建应用双向 AI 对话配置（含回调路径 /api/inbound/wecom、CorpID、AgentId、白名单与密钥配置状态，敏感字段已脱敏）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={"type": "object", "properties": {}},
            handler=_tool_get_wecom_agent_config,
        ),
        AgentToolSpec(
            name="update_wecom_agent_config",
            category="notify_im",
            category_label="通知与 IM 渠道",
            label="配置企业微信双向智能体",
            description="保存企业微信自建应用双向回调配置（启用开关、CorpID、AgentId、Secret、Token、43位 EncodingAESKey、允许对话的 UserID 白名单 allowed_users、默认接收人 default_touser、自动转存链接开关 auto_save_links）。敏感凭据自动 Fernet 加密存储。",
            default_risk="high",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean", "description": "是否启用企业微信双向 AI 智能体"},
                    "corp_id": {"type": "string", "description": "企业微信 CorpID"},
                    "agent_id": {"type": "string", "description": "自建应用 AgentId"},
                    "corp_secret": {"type": "string", "description": "自建应用 Secret（留空不传保持不变）"},
                    "token": {"type": "string", "description": "接收消息服务器 Token"},
                    "encoding_aes_key": {"type": "string", "description": "43 位 EncodingAESKey"},
                    "api_origin": {"type": "string", "description": "可选企业微信 API 反代地址，默认 https://qyapi.weixin.qq.com"},
                    "allowed_users": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "允许对话的企微 UserID 白名单（留空默认拒绝，强烈建议填写）",
                    },
                    "allow_all_users": {"type": "boolean", "description": "白名单为空时是否放行全部成员（默认 false，不推荐）"},
                    "default_touser": {"type": "string", "description": "默认测试接收人 UserID"},
                    "auto_save_links": {"type": "boolean", "description": "收到网盘分享或磁力链接时是否自动转存"},
                },
            },
            handler=_tool_update_wecom_agent_config,
            summary_builder=_summarize_wecom_update,
        ),
        AgentToolSpec(
            name="test_wecom_agent_connection",
            category="notify_im",
            category_label="通知与 IM 渠道",
            label="测试企业微信智能体发送",
            description="使用当前已保存的企业微信双向智能体配置向指定 UserID（或默认接收人）发送一条连通性测试消息。",
            default_risk="read",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "to_user": {"type": "string", "description": "可选测试接收人企微 UserID，留空使用 default_touser"},
                },
            },
            handler=_tool_test_wecom_agent_connection,
        ),
    ]


TOOL_REGISTRY: list[AgentToolSpec] = _build_registry()
TOOL_MAP: dict[str, AgentToolSpec] = {t.name: t for t in TOOL_REGISTRY}


def list_tool_catalog(current: CurrentUser | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for spec in TOOL_REGISTRY:
        row = spec.to_catalog_item()
        row["allowed"] = True if current is None else _has_perm(current, spec.required_permission)
        items.append(row)
    return items


def get_openai_tools_for_user(current: CurrentUser) -> list[dict[str, Any]]:
    return [spec.to_openai_schema() for spec in TOOL_REGISTRY if _has_perm(current, spec.required_permission)]


def execute_tool(
    db: Session,
    current: CurrentUser,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    spec = TOOL_MAP.get(tool_name)
    if spec is None:
        return {"ok": False, "error": f"未知工具：{tool_name}"}
    if not _has_perm(current, spec.required_permission):
        return {"ok": False, "error": f"当前账号缺少执行 `{tool_name}` 所需权限（{spec.required_permission}）"}
    try:
        return spec.handler(db, current, arguments or {})
    except Exception as exc:
        logger.warning("AI Agent 执行工具失败 tool=%s err=%s", tool_name, exc)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
