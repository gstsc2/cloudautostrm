"""Read-only workspace search. Select only fields needed by the result list."""
from __future__ import annotations

from collections import Counter
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.core.permissions import DRIVE_ACCOUNT_READ, TASK_READ
from app.models.drive_account import DriveAccount
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.models.workflow import WorkflowDefinition

_GROUPS = {
    "task": "追剧任务",
    "monitor_source": "监控目录",
    "workflow": "可视化工作流",
    "drive_account": "网盘账号",
}
_DRIVE_NAMES = {
    "115": "115 网盘",
    "quark": "夸克网盘",
    "123pan": "123 云盘",
    "aliyun": "阿里云盘",
    "cloud189": "天翼云盘",
    "cloud139": "移动云盘",
    "uc": "UC 网盘",
    "guangya": "光鸭云盘",
    "xunlei": "迅雷网盘",
    "baidu": "百度网盘",
    "openlist": "OpenList",
}


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _item(kind: str, row_id: int, label: str, enabled: bool, *, desc: str, to: str) -> dict[str, Any]:
    label = scrub_sensitive_text(label, max_len=120)
    badge = "启用" if enabled else "已停用"
    if kind == "task":
        # The navigation query must not reintroduce credentials removed from the label.
        to += f"?q={quote(label, safe='')}"
    elif kind == "drive_account":
        desc = f"{desc} · {badge}"
    return {
        "id": f"{kind}:{row_id}",
        "entity_id": int(row_id),
        "kind": kind,
        "group": _GROUPS[kind],
        "label": label,
        "desc": scrub_sensitive_text(desc, max_len=120),
        "badge": badge,
        "enabled": bool(enabled),
        "to": to,
    }


def search_workspace_entities(
    db: Session, *, query: str, permissions: set[str], limit_per_group: int = 5
) -> dict[str, Any]:
    q = query.strip()
    if not q or len(q) > 100:
        return {"query": q, "items": [], "counts": {}}
    limit = max(1, min(10, limit_per_group))
    pattern = f"%{_escape_like(q.lower())}%"
    items = []

    def matching_rows(model, *columns):
        # Project only the searchable columns and the two fields needed for navigation/status.
        matches = or_(*(func.lower(col).like(pattern, escape="\\") for col in columns))
        stmt = select(model.id, *columns, model.enabled).where(matches).order_by(model.id).limit(limit)
        return db.execute(stmt.execution_options(autoflush=False))

    if TASK_READ in permissions:
        for task in matching_rows(Task, Task.taskname, Task.account_name, Task.savepath):
            desc = " · ".join(part for part in (task.account_name, task.savepath) if part)
            items.append(_item("task", task.id, task.taskname, task.enabled, desc=desc, to="/tasks"))

        for source in matching_rows(MonitorSource, MonitorSource.name, MonitorSource.account_name):
            items.append(_item(
                "monitor_source", source.id, source.name, source.enabled,
                desc=source.account_name or "本地目录", to="/organize/directories",
            ))

        for wf in matching_rows(WorkflowDefinition, WorkflowDefinition.name):
            items.append(_item(
                "workflow", wf.id, wf.name, wf.enabled, desc="可视化工作流", to=f"/workflows?id={wf.id}",
            ))

    if DRIVE_ACCOUNT_READ in permissions:
        for acc in matching_rows(DriveAccount, DriveAccount.name, DriveAccount.drive_type):
            items.append(_item(
                "drive_account", acc.id, acc.name, acc.enabled,
                desc=_DRIVE_NAMES.get(acc.drive_type.lower(), "网盘"), to=f"/drives?account_id={acc.id}",
            ))

    return {"query": q, "items": items, "counts": dict(Counter(item["kind"] for item in items))}
