"""v2.66.0: TaskExecutor 执行成功摘要构建与异常/封禁/失效收尾阶段。"""

from __future__ import annotations

import json
import logging
import traceback
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.extensions.runtime.drama_executor import SkipTask
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.plugin_hooks import plugin_key_from_definition
from app.extensions.runtime.task_executor_parts.drama_links_runner import SHARE_LINK_STAGES
from app.services.drama_share_expiry import is_invalid_share
from app.extensions.runtime.task_executor_parts.history_and_state import (
    ExecutionPayload,
    _plugin_meta_value,
    _truncate,
)
from app.models.task import Task
from app.services import audit, drama_autosource_ephemeral as ephemeral

logger = logging.getLogger(__name__)


class TaskBodyFinalizeMixin:
    def _build_success_summary_and_status(
        self,
        *,
        task: Task,
        task_id: int,
        tree: Any,
        adapter: Any,
        plugins: list[Any],
        has_new_files: bool,
        log: ExecutionLog,
    ) -> ExecutionPayload:
        partial_reason = getattr(tree, "_partial_reason", None)
        partial_message = getattr(tree, "_partial_message", None)
        missing_episodes = list(getattr(tree, "_missing_episodes", None) or [])
        risk_file_count = int(getattr(tree, "_risk_file_count", 0) or 0)
        risk_file_names = list(getattr(tree, "_risk_file_names", None) or [])
        quality_waiting_count = int(getattr(tree, "_quality_waiting_count", 0) or 0)
        quality_upgrade_count = int(getattr(tree, "_quality_upgrade_count", 0) or 0)
        final_status = "partial" if partial_reason == "quota_exhausted" else "success"
        if partial_reason == "quota_exhausted":
            final_message = f"部分完成（reason=quota_exhausted）：{partial_message or '空间不足或配额耗尽'}"
            if missing_episodes:
                final_message += f"；未转存 {len(missing_episodes)} 项"
        elif quality_waiting_count > 0 and not has_new_files:
            final_message = f"已挂起 {quality_waiting_count} 项等待高画质"
        else:
            final_message = "执行完成"
            notes: list[str] = []
            if quality_upgrade_count > 0:
                notes.append(f"洗版升级 {quality_upgrade_count} 项")
            if quality_waiting_count > 0:
                notes.append(f"另有 {quality_waiting_count} 项等待高画质")
            if notes:
                final_message += f"（{'，'.join(notes)}）"
        if risk_file_count > 0:
            risk_note = f"风控文件 {risk_file_count} 个已跳过"
            final_message = f"{final_message}；{risk_note}"
            try:
                from app.services import operation_logs as _op_logs

                self._write_with_session(
                    lambda db: _op_logs.write_operation_log(
                        db,
                        module="monitor_organize",
                        action="risk_file_skip",
                        status="partial",
                        trigger="task_run",
                        target_type="task",
                        target_id=str(task_id),
                        target_name=str(task.taskname or ""),
                        summary=risk_note,
                        detail={
                            "task_id": task_id,
                            "risk_file_count": risk_file_count,
                            "risk_file_names": risk_file_names[:50],
                        },
                    )
                )
            except Exception as risk_log_exc:
                logger.debug("写入风控文件跳过日志失败 task_id=%s err=%s", task_id, risk_log_exc)

        if partial_reason == "quota_exhausted":
            try:
                from app.services import operation_logs as _op_logs

                self._write_with_session(
                    lambda db: _op_logs.write_operation_log(
                        db,
                        module="drama",
                        action="run",
                        status="partial",
                        trigger="task_run",
                        target_type="task",
                        target_id=str(task_id),
                        target_name=str(task.taskname or ""),
                        summary=final_message,
                        detail={
                            "task_id": task_id,
                            "reason": "quota_exhausted",
                            "message": partial_message,
                            "missing_episodes": missing_episodes[:100],
                            "transfer_count": int(getattr(tree, "_transfer_count", 0) or 0),
                        },
                    )
                )
            except Exception as partial_log_exc:
                logger.debug("写入配额降级 partial 日志失败 task_id=%s err=%s", task_id, partial_log_exc)

        for row in getattr(tree, "_transferred_history_entries", ()) or ():
            if row.get("source_share_ref"):
                log.line(f"来源 S{row.get('season')}E{row.get('episode')} {row['source_share_ref']}")
        log.set_stage("end")
        log.section("程序结束")
        finished_at_local = datetime.now(timezone.utc).replace(tzinfo=None)
        duration_s = (finished_at_local - log.started_at).total_seconds()
        log.line(f"状态: {final_status}")
        log.line(f"运行时长: {duration_s:.2f}s")
        redact = ephemeral.safe_log if ephemeral.is_linkless_autosource(task) else str
        payload = ExecutionPayload(
            status=final_status,
            message=redact(final_message),
            tree_summary=redact(str(getattr(tree, "_combined_summary", None) or tree)),
            stage=log.stage,
            run_log=redact(log.render()),
            adapter_snapshot={
                'name': getattr(adapter, 'nickname', ''),
                'drive_type': getattr(adapter, 'DRIVE_TYPE', ''),
                'active': bool(getattr(adapter, 'is_active', False)),
            },
            plugins_snapshot=[
                {
                    'plugin_key': plugin_key_from_definition(item.get('definition')),
                    'enabled': bool(_plugin_meta_value(item.get('config'), 'enabled', False)),
                    'runtime_status': _plugin_meta_value(item.get('config'), 'runtime_status', None),
                }
                for item in plugins
            ],
        )
        return payload

    def _handle_task_body_exception(
        self,
        *,
        exc: Exception,
        task: Task,
        task_id: int,
        task_data: dict[str, Any],
        adapter: Any,
        plugins: list[Any],
        persist_execution: bool,
        log: ExecutionLog,
        repair_banned_after: bool,
        audit_enabled: bool,
        audit_actor: Any,
        audit_source: str,
        audit_ip: str | None,
    ) -> ExecutionPayload:
        linkless = task_data.get("_linkless") or ephemeral.is_linkless_autosource(task)
        status = 'skipped' if isinstance(exc, SkipTask) else 'failed'
        stage = log.stage or "unknown"
        message = str(exc).strip() or type(exc).__name__
        if linkless:
            message = ephemeral.safe_log(message)
        try:
            if isinstance(exc, SkipTask):
                logger.info(
                    "任务跳过 task_id=%s task_uid=%s task_type=%s stage=%s reason=%s",
                    task_id,
                    str(getattr(task, "task_uid", "") or ""),
                    str(getattr(task, "task_type", "") or ""),
                    stage,
                    message,
                )
            else:
                logger.exception(
                    "任务执行异常 task_id=%s task_uid=%s task_type=%s stage=%s err=%s",
                    task_id,
                    str(getattr(task, "task_uid", "") or ""),
                    str(getattr(task, "task_type", "") or ""),
                    stage,
                    message,
                )
        except Exception as notify_exc:
            logger.debug("drama task notify hook skipped: %s", notify_exc)
        if (
            status == "failed"
            and str(getattr(task, "task_type", "") or "") == "drama"
            and not linkless and "selected_fids" not in (task_data.get("extra") or {})
            and stage in SHARE_LINK_STAGES
            and not task_data.get("_retryable_link_failure")
            and is_invalid_share(message)
            and not str(getattr(task, "shareurl_ban", "") or "").strip()
        ):
            if persist_execution and task_id > 0:
                attempted = int(task_data.get("_failover_attempted") or 0)
                ban_suffix = f"（已尝试 {attempted} 个链接）" if attempted > 1 else ""
                ban_text = f"阶段={stage}：{message}{ban_suffix}"
                self._write_with_session(
                    lambda db: setattr(db.get(Task, task_id), "shareurl_ban", ban_text)
                    if db.get(Task, task_id) is not None
                    else None
                )
        log.section("异常")
        log.line(f"阶段={stage}: {message}")

        if (
            repair_banned_after
            and not linkless and "selected_fids" not in (task_data.get("extra") or {})
            and persist_execution
            and task_id > 0
            and str(getattr(task, "task_type", "") or "") == "drama"
        ):
            log.section("自动修复")
            try:
                from app.services.drama_share_repair import repair_banned_drama_tasks

                repair_result = self._write_with_session(
                    lambda db: repair_banned_drama_tasks(
                        db,
                        task_ids={task_id},
                        allow_backup_requeue=False,
                    )
                )
                repaired_items = list((repair_result or {}).get("items") or [])
                if repaired_items:
                    item = repaired_items[0]
                    se = ""
                    if item.get("season") is not None and item.get("episode") is not None:
                        se = f" S{int(item['season']):02d}E{int(item['episode']):02d}"
                    from app.services.drama_share_expiry import redact_share_url_for_log

                    log.line(
                        "OK: 已自动修复换链"
                        f"{se} new={redact_share_url_for_log(item.get('new_shareurl'))}"
                    )
                elif int((repair_result or {}).get("checked") or 0) > 0:
                    log.line("跳过: 未找到可用的替换链接")
                else:
                    log.line("跳过: 不满足自动修复条件（需封禁/失效且关联 TMDB 剧集）")
            except Exception as repair_exc:
                logger.warning(
                    "手动运行后自动修复失败 task_id=%s err=%s",
                    task_id,
                    str(repair_exc).strip() or type(repair_exc).__name__,
                )
                log.line(f"失败: {str(repair_exc).strip() or type(repair_exc).__name__}")

        log.set_stage(stage)
        log.section("程序结束")
        finished_at_local = datetime.now(timezone.utc).replace(tzinfo=None)
        duration_s = (finished_at_local - log.started_at).total_seconds()
        log.line(f"状态: {status}")
        log.line(f"运行时长: {duration_s:.2f}s")
        payload = ExecutionPayload(
            status=status,
            message=f"阶段={stage}：{message}",
            tree_summary=None,
            stage=stage,
            run_log=ephemeral.safe_log(log.render()) if linkless else log.render(),
            adapter_snapshot={
                'name': getattr(adapter, 'nickname', ''),
                'drive_type': getattr(adapter, 'DRIVE_TYPE', ''),
                'active': bool(getattr(adapter, 'is_active', False)),
            },
            plugins_snapshot=[
                {
                    'plugin_key': plugin_key_from_definition(item.get('definition')),
                    'enabled': bool(_plugin_meta_value(item.get('config'), 'enabled', False)),
                    'runtime_status': _plugin_meta_value(item.get('config'), 'runtime_status', None),
                }
                for item in plugins
            ],
        )
        return payload
