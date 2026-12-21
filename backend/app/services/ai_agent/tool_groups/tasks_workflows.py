"""AI Agent 工具组 3：追剧任务、资源搜索与求片审批（4 个工具）。"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.permissions import SUBREQ_WRITE, TASK_READ, TASK_RUN
from app.db.session import SessionLocal
from app.services.ai_agent.tool_groups.common import AgentToolSpec

logger = logging.getLogger(__name__)


def _tool_list_drama_tasks(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    import json

    from sqlalchemy import select

    from app.models.tmdb_media_cache import TMDBMediaCache
    from app.services.drama_quality_policy import (
        normalize_quality_state,
        prune_quality_state,
        resolve_effective_quality_policy,
    )
    from app.services.system_settings import get_drama_quality_policy
    from app.services.tasks import list_tasks

    rows = list_tasks(db)
    global_qp = get_drama_quality_policy(db)
    slice_rows = rows[:50]

    tmdb_ids = sorted({int(t.tmdb_id) for t in slice_rows if getattr(t, "tmdb_id", None)})
    genres_by_key: dict[tuple[str, int], Any] = {}
    if tmdb_ids:
        cache_rows = db.execute(
            select(TMDBMediaCache.media_type, TMDBMediaCache.tmdb_id, TMDBMediaCache.payload_json)
            .where(TMDBMediaCache.tmdb_id.in_(tmdb_ids))
            .order_by(TMDBMediaCache.updated_at.desc())
        ).all()
        for mt_val, tid_val, raw_payload in cache_rows:
            ckey = (str(mt_val or "").strip().lower(), int(tid_val))
            if ckey in genres_by_key or not raw_payload:
                continue
            try:
                parsed = json.loads(raw_payload)
                if isinstance(parsed, dict):
                    genres_by_key[ckey] = parsed.get("genres")
            except (TypeError, ValueError) as exc:
                logger.debug("_tool_list_drama_tasks parse tmdb genres skipped: %s", exc)

    task_items: list[dict[str, Any]] = []
    waiting_tasks_cnt = 0
    for t in slice_rows:
        extra: dict[str, Any] = {}
        if getattr(t, "extra_json", None):
            try:
                parsed_ex = json.loads(t.extra_json)
                if isinstance(parsed_ex, dict):
                    extra = parsed_ex
            except (TypeError, ValueError) as exc:
                logger.debug("_tool_list_drama_tasks parse extra_json skipped task_id=%s: %s", getattr(t, "id", None), exc)
        mt_s = str(getattr(t, "tmdb_media_type", "") or "").strip().lower()
        tid_i = int(getattr(t, "tmdb_id", 0) or 0)
        eff_qp = resolve_effective_quality_policy(
            global_qp,
            task_or_data=t,
            tmdb_genres=genres_by_key.get((mt_s, tid_i)) if tid_i > 0 else None,
        )
        q_state = prune_quality_state(normalize_quality_state(extra.get("quality_state")))
        pending_cnt = len(q_state.get("pending_episodes") or {})
        upgraded_cnt = len(q_state.get("upgraded_episodes") or {})
        if pending_cnt > 0:
            waiting_tasks_cnt += 1
        task_items.append(
            {
                "id": int(t.id),
                "taskname": str(t.taskname),
                "task_type": str(getattr(t, "task_type", "") or ""),
                "account_name": t.account_name,
                "savepath": t.savepath,
                "enabled": bool(getattr(t, "enabled", True)),
                "shareurl": (t.shareurl or "")[:120],
                "quality_mode": eff_qp.mode if eff_qp.enabled else "fast",
                "pending_wait_count": pending_cnt,
                "upgraded_count": upgraded_cnt,
                "high_quality_unavailable_hint": bool(q_state.get("high_quality_unavailable_hint")),
            }
        )

    return {
        "ok": True,
        "total": len(rows),
        "quality_waiting_tasks": waiting_tasks_cnt,
        "tasks": task_items,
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
            "message": str(getattr(execution, "message", "") or ""),
            "tree_summary": str(getattr(execution, "tree_summary", "") or ""),
            "summary": str(
                getattr(execution, "message", "")
                or getattr(execution, "tree_summary", "")
                or getattr(execution, "summary", "")
                or ""
            ),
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
                "title": it.get("taskname") or it.get("title") or it.get("name"),
                "drive_type": it.get("drive_type"),
                "url": it.get("url") or it.get("shareurl"),
                "source": it.get("source"),
            }
            for it in items_list[:limit]
        ],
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


def build_tool_specs() -> list[AgentToolSpec]:
    return [
                AgentToolSpec(
                    name="list_drama_tasks",
                    category="tasks_workflow",
                    category_label="任务与工作流",
                    label="查看追剧与转存任务",
                    description="列出所有追剧/转存任务的 ID、名称、所属网盘、保存目录、启用状态及画质等待/洗版汇总（只读）。",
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
    ]
