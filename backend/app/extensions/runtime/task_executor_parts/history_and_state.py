"""v2.66.0: TaskExecutor 状态持久化、转存历史、画质状态、快照与 `drama_episode_progress_index` 收敛。"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from treelib import Tree

from app.extensions.runtime.drama_orchestrator.multi_version import drama_destination_options
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.services.drive_account_lsdir_scan import _build_target_paths, trigger_drive_account_lsdir_targeted_scan
from app.services.task_share_links import load_share_links

logger = logging.getLogger(__name__)


def _te_mod():
    from app.extensions.runtime import task_executor

    return task_executor


def _plugin_meta_value(payload: Any, key: str, default=None):
    if isinstance(payload, dict):
        return payload.get(key, default)
    return getattr(payload, key, default)


def _truncate(s: str, max_len: int) -> str:
    s = str(s or "")
    if max_len <= 0:
        return ""
    if len(s) <= max_len:
        return s
    return f"{s[:max_len]}...(truncated,len={len(s)})"


def _safe_json_list(payload: str | None) -> list[Any]:
    if not payload:
        return []
    try:
        data = json.loads(payload)
    except (TypeError, ValueError) as exc:
        logger.debug("task_executor parse json list failed: %s", exc)
        return []
    return data if isinstance(data, list) else []


def _normalize_transferred_history(entries: list[Any] | None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw in entries or []:
        if not isinstance(raw, dict):
            continue
        origin_name = str(raw.get("origin_name") or "").strip()
        target_name = str(raw.get("target_name") or "").strip()
        saved_fid = str(raw.get("saved_fid") or "").strip() or None
        saved_at = str(raw.get("saved_at") or "").strip() or None
        if not origin_name and not target_name:
            continue
        item: dict[str, Any] = {
            "origin_name": origin_name or None,
            "target_name": target_name or None,
            "saved_fid": saved_fid,
            "saved_at": saved_at,
        }
        relative_dir = str(raw.get("relative_dir") or "").strip().strip("/")
        if relative_dir:
            item["relative_dir"] = relative_dir
        raw_season = raw.get("season")
        if raw_season is not None and not isinstance(raw_season, bool):
            try:
                sn_val = int(raw_season)
                if sn_val >= 0:
                    item["season"] = sn_val
            except (TypeError, ValueError) as exc:
                logger.debug("normalize_transferred_history skip invalid season=%r: %s", raw_season, exc)
        raw_ep = raw.get("episode")
        if raw_ep is not None and not isinstance(raw_ep, bool):
            try:
                ep_val = int(raw_ep)
                if ep_val > 0:
                    item["episode"] = ep_val
            except (TypeError, ValueError) as exc:
                logger.debug("normalize_transferred_history skip invalid episode=%r: %s", raw_ep, exc)
        ep_key = str(raw.get("ep_key") or "").strip()
        if ep_key:
            item["ep_key"] = ep_key
        variant = str(raw.get("content_variant") or "").strip()
        if variant:
            item["content_variant"] = variant
        result.append(item)
    return result


def _merge_transferred_history(
    existing: list[dict[str, Any]] | None,
    new_entries: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for raw in (existing or []) + (new_entries or []):
        item = _normalize_transferred_history([raw])
        if not item:
            continue
        current = item[0]
        origin_name = str(current.get("origin_name") or "").strip()
        target_name = str(current.get("target_name") or "").strip()
        key = (origin_name, target_name, current.get("relative_dir", ""))
        if key in seen:
            continue
        seen.add(key)
        merged.append(current)
    return merged


@dataclass(slots=True)
class ExecutionPayload:
    status: str
    message: str | None
    tree_summary: str | None
    stage: str | None
    run_log: str | None
    adapter_snapshot: dict[str, Any]
    plugins_snapshot: list[dict[str, Any]]


class TaskStateHelpersMixin:
    @staticmethod
    def _read_with_session(loader):
        with _te_mod().SessionLocal() as db:
            return loader(db)

    @staticmethod
    def _write_with_session(writer):
        with _te_mod().SessionLocal() as db:
            from app.services.drama_writer_scope import bind_callbacks
            bind_callbacks(db)
            result = writer(db)
            db.commit()
            return result

    @staticmethod
    def _persist_execution_detached(
        execution: TaskExecution,
        *,
        transferred_entries: list[dict[str, Any]] | None = None,
    ) -> TaskExecution:
        def _persist(db: Session) -> None:
            from app.services.drama_candidate_log import safe_log
            execution.run_log = safe_log(execution.run_log)
            execution.message = safe_log(execution.message)
            db.add(execution)
            db.flush()
            try:
                from app.services.execution_logs_v2 import persist_task_execution_v2

                persist_task_execution_v2(db, execution=execution, transferred_entries=transferred_entries)
            except Exception as v2_exc:
                logger.debug("写入执行日志拆表 v2 跳过 execution_id=%s err=%s", getattr(execution, "id", None), v2_exc)
            db.expunge(execution)

        with _te_mod().SessionLocal() as db:
            _persist(db)
            db.commit()
        return execution

    def _trigger_targeted_lsdir_refresh(self, *, task: Task, task_data: dict[str, Any], adapter: Any, tree: Tree, log: ExecutionLog) -> bool:
        if str(task_data.get("task_type") or "") != "drama":
            return False
        savepath = str(task_data.get("savepath") or "").strip()
        if not savepath:
            log.line("ls_dir 缓存增量刷新: 跳过（缺少 savepath）")
            return False
        account_name = str(getattr(adapter, "account_name", "") or task_data.get("account_name") or "").strip()
        if not account_name:
            log.line("ls_dir 缓存增量刷新: 跳过（缺少 account_name）")
            return False
        account_row = self._read_with_session(
            lambda db: db.execute(select(DriveAccount.id, DriveAccount.drive_type).where(DriveAccount.name == account_name)).first()
        )
        if account_row is None:
            log.line("ls_dir 缓存增量刷新: 跳过（无法解析账号）")
            return False
        account_id = int(account_row[0])
        account_drive_type = str(account_row[1] or "")
        changed_relative_dirs = getattr(tree, "_changed_relative_dirs", None)
        try:
            targets = _build_target_paths(savepath, changed_relative_dirs if isinstance(changed_relative_dirs, list) else [], recursive_savepath=False)
        except ValueError as exc:
            log.line(f"ls_dir 缓存增量刷新: 跳过（{exc}）")
            return False
        savepath = targets[0][0]
        relative_dir_paths = [path.removeprefix(savepath.rstrip("/") + "/") for path, _ in targets[1:]]
        source = f"task_executor.drama.task_id={int(getattr(task, 'id', 0) or 0)}"
        queued = trigger_drive_account_lsdir_targeted_scan(
            account_id,
            savepath=savepath,
            relative_dir_paths=relative_dir_paths,
            allow_static_path_rescan=True, include_static_base=False,
            trigger_strm=False,  # 追剧联动批次收尾统一处理，监控接管时由整理流程负责。
            source=source,
        )
        # v2.50.0 (M-14): 追剧转存完成后统一经由变更协调中枢直推唤醒匹配监控整理源
        try:
            from app.services.cache_freshness_coordinator import notify_mutation

            mutated_paths = [path for path, _ in targets]
            notify_mutation(
                {"id": account_id, "name": account_name, "drive_type": account_drive_type},
                mutated_paths,
                write_through_done=True,
                invalidate_adapter_cache=False,
                source=source,
                wake_monitor=True,
            )
        except Exception as hook_exc:
            logger.debug("drama task unified monitor wakeup skipped task_id=%s err=%s", getattr(task, "id", None), hook_exc)
        if queued:
            log.line(
                "ls_dir 缓存增量刷新: 已触发"
                f" account_id={account_id} savepath={savepath} touched_dirs={len(relative_dir_paths)}"
            )
        else:
            log.line("ls_dir 缓存增量刷新: 未入队（待刷队列已满或后台任务不可用）")
        return bool(queued)

    @staticmethod
    def _task_to_dict(task: Task) -> dict[str, Any]:
        from app.services.drama_cross_drive import json_object

        extra = json_object(task.extra_json)
        return {
            'task_uid': task.task_uid,
            'task_type': task.task_type,
            'taskname': task.taskname,
            'shareurl': task.shareurl,
            'savepath': task.savepath,
            'pattern': task.pattern or '',
            'replace': task.replace or '',
            'enddate': task.enddate,
            'ignore_extension': task.ignore_extension,
            'sort_index': task.sort_index,
            'startfid': task.startfid,
            'account_name': task.account_name,
            'update_subdir': task.update_subdir,
            'tmdb_id': task.tmdb_id,
            'tmdb_media_type': task.tmdb_media_type,
            'enabled': task.enabled,
            'addition': json.loads(task.addition_json) if task.addition_json else {},
            'extra': extra,
            **drama_destination_options(extra if isinstance(extra, dict) else {}),
            'transferred_history': _safe_json_list(getattr(task, "transferred_history_json", None)),
            'shareurls': [x["url"] for x in load_share_links(task)],
        }

    def _persist_transferred_history(self, *, task: Task, tree: Tree, account_id: int | None = None,
                                     session: Session | None = None) -> None:
        task_id = int(getattr(task, "id", 0) or 0)
        if task_id <= 0:
            return
        new_entries = getattr(tree, "_transferred_history_entries", None)
        if not isinstance(new_entries, list) or not new_entries:
            return
        identity = ("task_uid", "tmdb_media_type", "tmdb_id", "episode_order_mode", "tmdb_episode_group_id")
        original = tuple(getattr(task, key, None) for key in identity)

        def _persist(db: Session) -> None:
            from app.services.drama_writer_scope import guard_callbacks
            guard_callbacks(db, [task_id])
            row = db.get(Task, task_id, with_for_update=True)
            if row is None:
                return
            if original != tuple(getattr(row, key, None) for key in identity):
                logger.warning("追剧任务 %s 已重新绑定，跳过旧执行的进度写入", task_id)
                return
            existing = _normalize_transferred_history(_safe_json_list(getattr(row, "transferred_history_json", None)))
            saved = _normalize_transferred_history(new_entries)
            merged = _merge_transferred_history(existing, saved)
            if account_id and task.tmdb_id and task.tmdb_media_type in ("movie", "tv"):
                from app.services.media_lineage.store import record_task_saves

                record_task_saves(db, account_id, task, saved)
            row.transferred_history_json = json.dumps(merged, ensure_ascii=False)
            self._sync_drama_progress_index_from_tree(task=task, tree=tree, account_id=account_id, db=db)

        if session is None:
            self._write_with_session(_persist)
        else:
            _persist(session)

    def _persist_quality_state(
        self,
        *,
        task: Task,
        tree: Tree,
        now_utc: datetime | None = None,
    ) -> None:
        """v2.59.0 Stage 1: 短会话写回 Task.extra_json['quality_state']（保留其余 extra 存量键 + 自动 TTL 裁剪）。"""
        task_id = int(getattr(task, "id", 0) or 0)
        if task_id <= 0 or not bool(getattr(tree, "_quality_state_dirty", False)):
            return
        new_state = getattr(tree, "_quality_state", None)
        if not isinstance(new_state, dict):
            return
        from app.services.drama_gap_fill_policy import _atomic_update_task_extra
        from app.services.drama_quality_policy import prune_quality_state

        def _persist(db: Session) -> None:
            def _mutate(extra_obj: dict[str, Any]) -> tuple[bool, None]:
                extra_obj["quality_state"] = prune_quality_state(new_state, now_utc=now_utc)
                return True, None

            try:
                _atomic_update_task_extra(db, task_id, _mutate, commit=False)
            except LookupError as exc:
                logger.debug("task_executor persist quality_state skipped missing task_id=%s: %s", task_id, exc)
                return

        self._write_with_session(_persist)

    def _capture_snapshot_outside_main_session(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        adapter: Any,
        log: ExecutionLog,
    ) -> int | None:
        from app.services.task_savepath_snapshot import capture_and_upsert_snapshot

        account_name = str(getattr(adapter, "account_name", "") or getattr(task, "account_name", "") or "").strip()
        with _te_mod().SessionLocal() as snapshot_db:
            snapshot_row = capture_and_upsert_snapshot(
                snapshot_db,
                task_uid=str(getattr(task, "task_uid", "") or "").strip(),
                savepath=task_data.get("savepath"),
                adapter=adapter,
                account_name=account_name,
                emit_line=log.line,
            )
            snapshot_db.commit()
            if snapshot_row is None:
                return None
            snapshot_db.refresh(snapshot_row)
            return int(getattr(snapshot_row, "id", 0) or 0) or None

    def _attach_snapshot_execution(self, *, snapshot_id: int | None, execution_id: int) -> None:
        if not snapshot_id or execution_id <= 0:
            return
        with _te_mod().SessionLocal() as link_db:
            row = link_db.get(TaskSavepathSnapshot, int(snapshot_id))
            if row is None:
                return
            row.task_execution_id = int(execution_id)
            link_db.commit()

    def _sync_drama_progress_index_from_tree(
        self,
        *,
        task: Task,
        tree: Tree | None,
        account_id: int | None = None,
        db: Session | None = None,
    ) -> int:
        """v2.66.0: 收敛顶层 TaskSavepathSnapshot 至 `drama_episode_progress_index` 单一进度视图。"""
        task_id = int(getattr(task, "id", 0) or 0)
        if task_id <= 0 or tree is None:
            return 0
        raw_entries = getattr(tree, "_transferred_history_entries", None)
        if not isinstance(raw_entries, list) or not raw_entries:
            return 0
        from app.services.drama_progress_index import extract_progress_entry_from_file, upsert_drama_episode_progress

        progress_entries: list[dict[str, Any]] = []
        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            final_name = str(item.get("target_name") or item.get("origin_name") or "").strip()
            if not final_name:
                continue
            parent = str(getattr(task, "savepath", "") or "")
            if item.get("relative_dir"):
                parent = f"{parent.rstrip('/')}/{item['relative_dir']}"
            parsed = extract_progress_entry_from_file(
                filename=final_name,
                full_path=parent,
                fid=str(item.get("saved_fid") or "").strip() or None,
                file_size=item.get("file_size"),
            )
            if parsed is not None:
                from app.services.task_savepath_snapshot import is_whole_episode
                if parsed["content_variant"] == "main" and any(
                    n and not is_whole_episode(n) for n in (item.get("origin_name"), final_name)
                ):
                    parsed["content_variant"] = "non_main"
                if item.get("season") is not None and item.get("episode") and parsed["season"] != 0:
                    parsed["season"] = int(item["season"])
                    parsed["episode"] = int(item["episode"])
                progress_entries.append(parsed)
        if not progress_entries:
            return 0

        def persist(session):
            return upsert_drama_episode_progress(
                session, task_id=task_id, account_id=account_id, entries=progress_entries,
            )

        return persist(db) if db is not None else self._write_with_session(persist)
