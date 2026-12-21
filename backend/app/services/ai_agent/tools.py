"""AI 智能体（Agent）业务工具注册表与执行入口。"""

from __future__ import annotations

from app.services import pro_engine_bridge as _pro

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.net_safety import mask_secrets, scrub_sensitive_text
from app.services.ai_agent.tool_groups import (
    drives_ops,
    notifications_wecom,
    organize_library,
    strm_emby,
    tasks_workflows,
    v3_ops,
)
from app.services.ai_agent.tool_groups.common import (
    AgentToolSpec,
    _has_perm,
    has_tool_permission,
    truncate_tool_output,
)

from app.services.ai_agent.tool_groups.organize_library import (
    _tool_apply_library_repair,
    _tool_delete_library_media,
    _tool_identify_media_filename,
    _tool_preview_library_repair,
    _tool_run_monitor_organize_task,
)
from app.services.ai_agent.tool_groups.strm_emby import (
    _tool_check_strm_and_emby_health,
    _tool_refresh_emby_media_targets,
    _tool_scrape_strm_nfo,
    _tool_sync_strm_files,
)

logger = logging.getLogger(__name__)

_TOOL_DISPLAY_ORDER: tuple[str, ...] = (
    'list_monitor_organize',
    'identify_media_filename',
    'run_monitor_organize_task',
    'preview_library_repair',
    'apply_library_repair',
    'renumber_variety_library',
    'scrape_strm_nfo',
    'check_strm_and_emby_health',
    'sync_strm_files',
    'refresh_drive_lsdir_cache',
    'refresh_emby_media_targets',
    'list_migrate_jobs',
    'migrate_library_work',
    'list_drama_tasks',
    'run_drama_task',
    'search_cloud_resources',
    'manage_subreq_requests',
    'get_system_overview',
    'browse_drive_files',
    'query_operation_logs',
    'query_drive_account_logs',
    'manage_drive_account',
    'run_system_selfcheck',
    'delete_library_media',
    'get_notification_config',
    'update_notification_config',
    'test_notification_channel',
    'get_wecom_agent_config',
    'update_wecom_agent_config',
    'test_wecom_agent_connection',
    'inspect_routing_and_cooldowns',
    'inspect_runtime_and_schedule',
    'list_visual_workflows',
    'trigger_visual_workflow',
    'cleanup_cas_or_replica_cache',
)


def _build_registry() -> list[AgentToolSpec]:
    collected: dict[str, AgentToolSpec] = {}
    for builder in (
        organize_library.build_tool_specs,
        strm_emby.build_tool_specs,
        tasks_workflows.build_tool_specs,
        drives_ops.build_tool_specs,
        notifications_wecom.build_tool_specs,
        v3_ops.build_v3_ops_tools,
    ):
        for spec in builder():
            if spec.name in collected:
                raise ValueError(f"重复注册 AI Agent 工具：{spec.name}")
            collected[spec.name] = spec

    ordered: list[AgentToolSpec] = []
    for name in _TOOL_DISPLAY_ORDER:
        if name in collected:
            ordered.append(collected.pop(name))
    ordered.extend(collected.values())
    return ordered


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
    _pro.require_assistant()
    spec = TOOL_MAP.get(tool_name)
    if spec is None:
        return {"ok": False, "error": f"未知工具：{tool_name}"}
    if not _has_perm(current, spec.required_permission):
        return {"ok": False, "http_status": 403, "error": f"当前账号缺少执行 `{tool_name}` 所需权限（{spec.required_permission}）"}
    try:
        return spec.handler(db, current, arguments or {})
    except Exception as exc:
        try:
            db.rollback()
        except Exception as rb_exc:
            logger.debug("AI Agent 工具失败回滚会话异常 tool=%s err=%s", tool_name, type(rb_exc).__name__)
        error = scrub_sensitive_text(mask_secrets(str(exc)))
        logger.warning("AI Agent 执行工具失败 tool=%s err=%s", tool_name, error)
        return {"ok": False, "error": f"{type(exc).__name__}: {error}"}


__all__ = [
    "AgentToolSpec",
    "TOOL_MAP",
    "TOOL_REGISTRY",
    "execute_tool",
    "get_openai_tools_for_user",
    "has_tool_permission",
    "list_tool_catalog",
    "truncate_tool_output",
]
