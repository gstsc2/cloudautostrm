"""v2.33.0 AI 智能体（Agent）全项目业务工具注册表与真实执行器。

覆盖 4 大业务领域共 24 个真实工具：
1. 媒体库整理、刮削 NFO、重命名与库内重整
2. STRM、302、三方对账、跨盘搬运与 Emby 刷库
3. 追剧任务、资源搜索、工作流与订阅求片
4. 网盘浏览、系统概览/自检、日志排障与安全软删除

三档风险级别：
- read  : 只读查询或 dry_run 预演，始终自动执行；
- medium: 常规写入（刷缓存/重建 STRM/刮削 NFO/重命名/整理/工作流/搬运不删源等），依 `auto_execute_medium` 决定自动或确认；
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
    )
    db.commit()
    items = list(res.get("items") or [])
    planned = [it for it in items if str(it.get("action") or "") not in ("", "skip", "unchanged", "noop")]
    return {
        "ok": True,
        "plan_id": res.get("plan_id"),
        "root": res.get("root"),
        "account_name": res.get("account_name"),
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
        dry_run=False,
        cleanup_empty_dirs=bool(args.get("cleanup_empty_dirs", False)),
        refresh_strm=bool(args.get("refresh_strm", True)),
        refresh_emby=bool(args.get("refresh_emby", False)),
    )
    return {"ok": True, "result": res}


def _tool_renumber_variety_library(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.monitor_organize.renumber import renumber_variety

    res = renumber_variety(
        db,
        root=str(args.get("root") or "/媒体库"),
        account_name=str(args.get("account_name") or "").strip() or None,
        dry_run=bool(args.get("dry_run", True)),
    )
    return {"ok": True, "result": res}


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
    return {"ok": True, "result": res}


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
    return {"ok": True, "result": res}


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
    limit = max(1, min(30, int(args.get("limit") or 15)))
    res = operation_logs.list_operation_logs(db, status=status, module=module, page=1, page_size=limit)
    rows = list(res.get("items") or []) if isinstance(res, dict) else []
    total = int(res.get("total") or len(rows)) if isinstance(res, dict) else len(rows)
    items_out: list[dict[str, Any]] = []
    for r in rows:
        if isinstance(r, dict):
            items_out.append({
                "id": r.get("id"),
                "module": r.get("module"),
                "action": r.get("action"),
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
    return {"ok": True, "result": res}


# =============================================================================
# 工具注册表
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
            description="扫描指定网盘媒体库目录，生成规范重命名/目录合并预览计划（只读，返回 plan_id）。建议在 apply_library_repair 前先调用。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string", "default": "/媒体库", "description": "媒体库根目录"},
                    "scope": {"type": "string", "description": "可选子目录范围，如 /媒体库/电视剧/韩剧"},
                    "account_name": {"type": "string", "description": "网盘账号名，如 夸克 / 电信网盘"},
                    "include_variety": {"type": "boolean", "default": False, "description": "是否包含综艺目录"},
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
            description="按 preview_library_repair 返回的 plan_id 执行网盘文件重命名/目录规整，并可选重建 STRM。",
            default_risk="medium",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "plan_id": {"type": "integer", "description": "preview_library_repair 返回的计划 ID"},
                    "root": {"type": "string", "default": "/媒体库"},
                    "account_name": {"type": "string", "description": "网盘账号名"},
                    "cleanup_empty_dirs": {"type": "boolean", "default": False},
                    "refresh_strm": {"type": "boolean", "default": True},
                    "refresh_emby": {"type": "boolean", "default": False},
                },
                "required": ["plan_id"],
            },
            handler=_tool_apply_library_repair,
            summary_builder=lambda a: (
                f"应用库内重整与批量重命名（plan #{a.get('plan_id')}）",
                f"将按预览批次 #{a.get('plan_id')} 对 {a.get('account_name') or '默认账号'} 的 {a.get('root') or '/媒体库'} 执行重命名/移动。",
            ),
        ),
        AgentToolSpec(
            name="renumber_variety_library",
            category="organize",
            category_label="整理与刮削",
            label="综艺存量库一键重编号",
            description="按综艺期号/版本对存量剧集重新编号。dry_run=true 为只读预览，dry_run=false 为真实网盘重命名。",
            default_risk="medium",
            required_permission=TASK_WRITE,
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string", "default": "/媒体库", "description": "待重编号目录"},
                    "account_name": {"type": "string", "description": "可选网盘账号名"},
                    "dry_run": {"type": "boolean", "default": True, "description": "true=只读预览，false=真实重命名"},
                },
            },
            handler=_tool_renumber_variety_library,
            risk_resolver=lambda a: "read" if bool(a.get("dry_run", True)) else "medium",
            summary_builder=lambda a: (
                f"执行综艺库重编号：{a.get('root') or '/媒体库'}",
                f"将对账号 {a.get('account_name') or '默认账号'} 目录 {a.get('root') or '/媒体库'} 执行真实重编号重命名。",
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
            description="按状态（failed/success/partial）和模块检索最近运行日志，用于排查错误根因（只读）。",
            default_risk="read",
            required_permission=TASK_READ,
            parameters={
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["failed", "success", "partial", "running"]},
                    "module": {"type": "string", "description": "可选模块名，如 library_migrate / monitor_organize / workflows"},
                    "limit": {"type": "integer", "default": 15},
                },
            },
            handler=_tool_query_operation_logs,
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
