"""AI Agent 工具组 3：追剧任务、资源搜索、工作流编排与求片审批（6 个工具）。"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.permissions import SUBREQ_WRITE, TASK_READ, TASK_RUN
from app.db.session import SessionLocal
from app.models.workflow import Workflow
from app.services.ai_agent.tool_groups.common import AgentToolSpec

logger = logging.getLogger(__name__)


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


def build_tool_specs() -> list[AgentToolSpec]:
    return [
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
    ]
