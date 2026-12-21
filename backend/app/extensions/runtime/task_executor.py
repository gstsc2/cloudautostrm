"""v2.66.0 精简任务调度器（<300L）：辅助步骤已按职责下沉至 `task_executor_parts/`，原入口与历史符号零破坏。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import datetime

from sqlalchemy.orm import Session
from treelib import Tree

from app.core.errors import bad_request
from app.db.session import SessionLocal
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drama_executor import DramaTaskExecutor, SkipTask, evaluate_drama_schedule_skip_reason
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.task_executor_parts import (
    ExecutionPayload,
    SHARE_LINK_STAGES,
    TaskBodyFinalizeMixin,
    TaskBodyPrepMixin,
    TaskBodyRunnerMixin,
    TaskDramaLinksMixin,
    TaskStateHelpersMixin,
    _merge_transferred_history,
    _normalize_transferred_history,
    _plugin_meta_value,
    _safe_json_list,
    _truncate,
)
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services import audit
from app.services.drama_share_autoupdate import is_115_auto_update_task, resolve_drama_shareurl_update

logger = logging.getLogger(__name__)


class TaskExecutor(
    TaskStateHelpersMixin,
    TaskDramaLinksMixin,
    TaskBodyPrepMixin,
    TaskBodyFinalizeMixin,
    TaskBodyRunnerMixin,
):
    def __init__(self, db: Session | None = None):
        self.db = db

    def _execute_with_adapter(self, adapter: Any, task_data: dict[str, Any]) -> Tree:
        pwd_id, passcode, pdir_fid, _ = adapter.extract_url(task_data['shareurl'])
        token_response = adapter.get_stoken(pwd_id, passcode)
        if token_response.get('status') != 200:
            raise RuntimeError(token_response.get('message') or '获取分享 token 失败')
        stoken = token_response['data']['stoken']
        detail = adapter.get_detail(pwd_id, stoken, '' if pdir_fid is None else str(pdir_fid))
        items = (((detail or {}).get('data') or {}).get('list')) or []

        tree = Tree()
        tree.create_node(task_data['taskname'], 'root')
        if not items:
            tree.create_node('无可处理文件', 'empty', parent='root')
            return tree

        for index, item in enumerate(items[:200], start=1):
            node_id = f'node-{index}'
            name = item.get('file_name') or item.get('name') or item.get('fid') or f'item-{index}'
            tree.create_node(str(name), node_id, parent='root')
        return tree

    def _execute_drama_task(self, adapter: Any, task_data: dict[str, Any], log: ExecutionLog | None) -> Tree:
        executor = DramaTaskExecutor(adapter=adapter, task_data=task_data, log=log)
        tree = executor.execute()
        try:
            setattr(tree, "_transfer_count", int(getattr(executor, "transfer_count", 0) or 0))
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("task_executor set _transfer_count skipped: %s", exc)
        return tree

    def run_task(
        self,
        task: Task,
        *,
        log: ExecutionLog | None = None,
        persist_execution: bool = True,
        account_manager: DatabaseAccountManager | None = None,
        init_account_for_task: bool = True,
        defer_plugins: bool = False,
        allow_drama_plugins: bool = False,
        keep_runtime_tree: bool = False,
        repair_banned_after: bool = False,
        audit_actor: Any = None,
        audit_source: str = audit.SOURCE_MANUAL,
        audit_ip: str | None = None,
        audit_enabled: bool = True,
        force_bypass_quality_wait: bool = False,
        quality_now_utc: datetime | None = None,
        bypass_runweek: bool = False,
    ) -> TaskExecution:
        """运行任务入口：统一在成功/异常出口写入运行审计，并按账号/目录接入写协调锁（v2.42.0）。"""
        from contextlib import ExitStack
        from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled

        from app.services.drama_writer_scope import task_writer

        assert_external_writes_enabled("追剧任务转存")
        log = log or ExecutionLog()
        try:
            # 等实际选中适配器后再加锁，覆盖转存及后续解压、插件写入。
            with task_writer(self.db, task, "task_executor", factory=SessionLocal), ExitStack() as write_lease:
                execution = self._run_task_body(
                    task,
                    write_lease=write_lease,
                    audit_source=audit_source,
                    log=log,
                    persist_execution=persist_execution,
                    account_manager=account_manager,
                    init_account_for_task=init_account_for_task,
                    defer_plugins=defer_plugins,
                    allow_drama_plugins=allow_drama_plugins,
                    keep_runtime_tree=keep_runtime_tree,
                    repair_banned_after=repair_banned_after,
                    force_bypass_quality_wait=force_bypass_quality_wait,
                    quality_now_utc=quality_now_utc,
                    bypass_runweek=bypass_runweek,
                )
        except Exception as exc:
            if audit_enabled:
                self._audit_task_run(
                    task=task, execution=None, actor=audit_actor,
                    source=audit_source, ip=audit_ip, exc=exc, log=log,
                )
            raise
        if audit_enabled:
            self._audit_task_run(
                task=task, execution=execution, actor=audit_actor,
                source=audit_source, ip=audit_ip,
            )
        return execution

    def _audit_task_run(
        self,
        *,
        task: Task,
        execution: TaskExecution | None,
        actor: Any = None,
        source: str = audit.SOURCE_MANUAL,
        ip: str | None = None,
        exc: Exception | None = None,
        log: ExecutionLog | None = None,
    ) -> None:
        """写入一条任务运行审计（成功/跳过/失败都记，失败带异常与运行日志）。"""
        try:
            task_type = str(getattr(task, "task_type", "") or "")
            type_label = "追剧任务" if task_type == "drama" else "任务"
            name = str(getattr(task, "taskname", "") or "")
            target_id = getattr(task, "id", None)
            act = audit.actor_for_source(actor, source)

            if execution is not None:
                status = str(getattr(execution, "status", "") or "")
                message = str(getattr(execution, "message", "") or "").strip()
                run_log = getattr(execution, "run_log", None)
                started = getattr(execution, "started_at", None)
                finished = getattr(execution, "finished_at", None)
            else:
                status = "failed"
                message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
                run_log = log.render() if log is not None and hasattr(log, "render") else None
                started = finished = None

            success = status == "success"
            dur = ""
            try:
                if started and finished:
                    dur = f"（用时 {int((finished - started).total_seconds())} 秒）"
            except Exception:
                dur = ""

            if success:
                has_new = bool(getattr(task, "_runtime_has_new_files", False))
                newpart = "有新文件转存" if has_new else "无新增文件"
                summary = f"运行{type_label}《{name}》：成功，{newpart}{dur}"
                error_message = None
            elif status == "skipped":
                summary = f"运行{type_label}《{name}》：跳过" + (f"——{message}" if message else "") + dur
                error_message = None
            else:
                summary = f"运行{type_label}《{name}》：失败——{message}{dur}"
                error_message = message or None

            audit.audit_log_standalone(
                actor=act,
                action="task.run",
                summary=summary,
                target_type="task",
                target_id=target_id,
                target_name=name,
                source=source,
                detail=run_log,
                success=success,
                error_message=error_message,
                ip=ip,
            )
        except Exception as e:  # 审计绝不影响主流程
            logger.debug("[audit] task.run 审计写入失败: %s", e)


__all__ = [
    "AdapterRegistry",
    "DatabaseAccountManager",
    "DramaTaskExecutor",
    "ExecutionLog",
    "ExecutionPayload",
    "SHARE_LINK_STAGES",
    "SessionLocal",
    "SkipTask",
    "TaskExecutor",
    "_merge_transferred_history",
    "_normalize_transferred_history",
    "_plugin_meta_value",
    "_safe_json_list",
    "_truncate",
    "bad_request",
    "evaluate_drama_schedule_skip_reason",
    "is_115_auto_update_task",
    "resolve_drama_shareurl_update",
]
