from __future__ import annotations

import json
import logging
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session
from treelib import Tree

from app.core.errors import bad_request
from app.db.session import SessionLocal
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.drama_executor import DramaTaskExecutor, SkipTask, evaluate_drama_schedule_skip_reason
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.plugin_hooks import PluginHookRunner, plugin_key_from_definition
from app.extensions.runtime.plugin_loader import sync_plugin_definitions
from app.extensions.runtime.plugin_registry import PluginRegistry
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.services import audit
from app.services.drama_share_autoupdate import is_115_auto_update_task, resolve_drama_shareurl_update
from app.services.drive_account_lsdir_scan import trigger_drive_account_lsdir_targeted_scan
from app.services.system_settings import get_save_rule_runtime_config
from app.services.task_share_links import (
    STATUS_INVALID,
    STATUS_OK,
    load_share_links,
    mark_link_status,
    pick_run_link_candidates,
)


# 分享链接相关阶段：这些阶段失败才把链接标为失效；全部链接失败才写入 shareurl_ban
SHARE_LINK_STAGES = {"share_parse", "get_stoken", "fetch_share_items"}


logger = logging.getLogger(__name__)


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


def _normalize_transferred_history(entries: list[Any] | None) -> list[dict[str, str | None]]:
    result: list[dict[str, str | None]] = []
    for raw in entries or []:
        if not isinstance(raw, dict):
            continue
        origin_name = str(raw.get("origin_name") or "").strip()
        target_name = str(raw.get("target_name") or "").strip()
        saved_fid = str(raw.get("saved_fid") or "").strip() or None
        saved_at = str(raw.get("saved_at") or "").strip() or None
        if not origin_name and not target_name:
            continue
        result.append(
            {
                "origin_name": origin_name or None,
                "target_name": target_name or None,
                "saved_fid": saved_fid,
                "saved_at": saved_at,
            }
        )
    return result


def _merge_transferred_history(
    existing: list[dict[str, str | None]] | None,
    new_entries: list[dict[str, str | None]] | None,
) -> list[dict[str, str | None]]:
    merged: list[dict[str, str | None]] = []
    seen: set[tuple[str, str]] = set()
    for raw in (existing or []) + (new_entries or []):
        item = _normalize_transferred_history([raw])
        if not item:
            continue
        current = item[0]
        origin_name = str(current.get("origin_name") or "").strip()
        target_name = str(current.get("target_name") or "").strip()
        key = (origin_name, target_name)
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


class TaskExecutor:
    def __init__(self, db: Session | None):
        self.db = db

    @staticmethod
    def _read_with_session(loader):
        with SessionLocal() as db:
            return loader(db)

    @staticmethod
    def _write_with_session(writer):
        with SessionLocal() as db:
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
            db.add(execution)
            db.flush()
            try:
                from app.services.execution_logs_v2 import persist_task_execution_v2

                persist_task_execution_v2(db, execution=execution, transferred_entries=transferred_entries)
            except Exception as v2_exc:
                logger.debug("写入执行日志拆表 v2 跳过 execution_id=%s err=%s", getattr(execution, "id", None), v2_exc)
            db.expunge(execution)

        with SessionLocal() as db:
            _persist(db)
            db.commit()
        return execution

    def _trigger_targeted_lsdir_refresh(self, *, task: Task, task_data: dict[str, Any], adapter: Any, tree: Tree, log: ExecutionLog) -> None:
        if str(task_data.get("task_type") or "") != "drama":
            return
        savepath = str(task_data.get("savepath") or "").strip()
        if not savepath:
            log.line("ls_dir 缓存增量刷新: 跳过（缺少 savepath）")
            return
        account_name = str(getattr(adapter, "account_name", "") or task_data.get("account_name") or "").strip()
        if not account_name:
            log.line("ls_dir 缓存增量刷新: 跳过（缺少 account_name）")
            return
        account_row = self._read_with_session(
            lambda db: db.execute(select(DriveAccount.id, DriveAccount.drive_type).where(DriveAccount.name == account_name)).first()
        )
        if account_row is None:
            log.line("ls_dir 缓存增量刷新: 跳过（无法解析账号）")
            return
        account_id = int(account_row[0])
        account_drive_type = str(account_row[1] or "")
        changed_relative_dirs = getattr(tree, "_changed_relative_dirs", None)
        relative_dir_paths = changed_relative_dirs if isinstance(changed_relative_dirs, list) else []
        source = f"task_executor.drama.task_id={int(getattr(task, 'id', 0) or 0)}"
        queued = trigger_drive_account_lsdir_targeted_scan(
            account_id,
            savepath=savepath,
            relative_dir_paths=[str(item or "") for item in relative_dir_paths],
            source=source,
        )
        # v2.50.0 (M-14): 追剧转存完成后统一经由变更协调中枢直推唤醒匹配监控整理源
        try:
            from app.services.cache_freshness_coordinator import notify_mutation

            norm_save = "/" + str(savepath or "").strip().strip("/")
            mutated_paths = [norm_save]
            for rel_d in relative_dir_paths:
                rel_clean = str(rel_d or "").strip().strip("/")
                if rel_clean:
                    mutated_paths.append(f"{norm_save.rstrip('/')}/{rel_clean}" if norm_save != "/" else f"/{rel_clean}")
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
            log.line("ls_dir 缓存增量刷新: 跳过（账号已有扫描任务运行中）")

    @staticmethod
    def _task_to_dict(task: Task) -> dict[str, Any]:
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
            'extra': json.loads(task.extra_json) if task.extra_json else {},
            'transferred_history': _safe_json_list(getattr(task, "transferred_history_json", None)),
            'shareurls': [x["url"] for x in load_share_links(task)],
        }

    def _persist_transferred_history(self, *, task: Task, tree: Tree) -> None:
        task_id = int(getattr(task, "id", 0) or 0)
        if task_id <= 0:
            return
        new_entries = getattr(tree, "_transferred_history_entries", None)
        if not isinstance(new_entries, list) or not new_entries:
            return
        def _persist(db: Session) -> None:
            row = db.get(Task, task_id)
            if row is None:
                return
            existing = _normalize_transferred_history(_safe_json_list(getattr(row, "transferred_history_json", None)))
            merged = _merge_transferred_history(existing, _normalize_transferred_history(new_entries))
            row.transferred_history_json = json.dumps(merged, ensure_ascii=False)

        self._write_with_session(_persist)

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
        from app.services.drama_quality_policy import prune_quality_state

        def _persist(db: Session) -> None:
            row = db.get(Task, task_id)
            if row is None:
                return
            extra_obj: dict[str, Any] = {}
            if getattr(row, "extra_json", None):
                try:
                    parsed = json.loads(row.extra_json)
                    if isinstance(parsed, dict):
                        extra_obj = parsed
                except (TypeError, ValueError) as exc:
                    logger.debug("task_executor parse extra_json for quality_state failed task_id=%s: %s", task_id, exc)
            extra_obj["quality_state"] = prune_quality_state(new_state, now_utc=now_utc)
            row.extra_json = json.dumps(extra_obj, ensure_ascii=False)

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
        with SessionLocal() as snapshot_db:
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
        with SessionLocal() as link_db:
            row = link_db.get(TaskSavepathSnapshot, int(snapshot_id))
            if row is None:
                return
            row.task_execution_id = int(execution_id)
            link_db.commit()

    def _execute_with_adapter(self, adapter: Any, task_data: dict[str, Any]) -> Tree:
        pwd_id, passcode, pdir_fid, _ = adapter.extract_url(task_data['shareurl'])
        token_response = adapter.get_stoken(pwd_id, passcode)
        if token_response.get('status') != 200:
            raise RuntimeError(token_response.get('message') or '获取分享 token 失败')
        stoken = token_response['data']['stoken']
        detail = adapter.get_detail(pwd_id, stoken, pdir_fid or '')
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

    def _execute_drama_all_links(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        adapter: Any,
        log: ExecutionLog,
        persist_execution: bool,
    ) -> Tree:
        task_id = int(getattr(task, "id", 0) or 0)
        persist_links = bool(persist_execution and task_id > 0)

        payload_urls = task_data.get("shareurls")
        if task_id <= 0 and isinstance(payload_urls, list) and payload_urls:
            candidates = list(dict.fromkeys(str(x or "").strip() for x in payload_urls if str(x or "").strip()))
        else:
            candidates = pick_run_link_candidates(task)
        active_url = str(task_data.get("shareurl") or "").strip()
        if not candidates:
            candidates = [active_url] if active_url else []
        if not candidates and task_id > 0:
            # F-073: 零链接任务执行时先尝试即时自动搜源回填链接
            log.set_stage("auto_search_backfill")
            log.section("零链接自动搜源")
            try:
                backfill = self._write_with_session(
                    lambda db: resolve_drama_shareurl_update(db, db.get(Task, task_id), respect_toggle=False)
                    if db.get(Task, task_id) is not None
                    else {"updated": False}
                )
                new_url = str((backfill or {}).get("new_shareurl") or "").strip()
                if new_url:
                    candidates = [new_url]
                    active_url = new_url
                    task_data["shareurl"] = new_url
                    log.line(f"OK: 自动搜源命中并回填分享链接 {new_url}")
                else:
                    log.line(f"提示: 暂未搜到可用分享链接（{backfill.get('reason') or 'no_candidates'}）")
            except Exception as exc:
                log.line(f"WARN: 自动搜源异常 err={exc}")
        if not candidates:
            if bool((task_data.get("extra") or {}).get("auto_search", {}).get("enabled")):
                raise SkipTask("暂未搜到可用分享链接，等待下轮自动搜源")
            raise bad_request("TASK_SHAREURL_INVALID", "没有可用的分享链接")

        total = len(candidates)
        
        original_startfid = str(task_data.get("startfid") or "").strip()

        # 本次运行前已是 invalid 的链接：全部链接都失效时 pick_run_link_candidates 会回退为重试活跃链接，
        # 仅对「本次新失效」的链接发通知，避免同一条失效链接每轮调度重复推送
        previously_invalid: set[str] = set()
        if task_id > 0:
            try:
                previously_invalid = {
                    str(x.get("url") or "").strip()
                    for x in load_share_links(task)
                    if str(x.get("status") or "") == STATUS_INVALID
                }
            except Exception:
                previously_invalid = set()

        trees: list[Tree] = []
        summaries: list[str] = []
        transfer_total = 0
        changed_dirs: list[str] = []
        history_entries: list[Any] = []
        ok_count = 0
        last_exc: Exception | None = None
        last_stage = ""
        last_message = ""
        newly_invalid_links: list[dict[str, str]] = []
        round_saved_ep_keys: set[str] = set()

        for index, url in enumerate(candidates, start=1):
            task_data["shareurl"] = url
            task_data["_failover_attempted"] = index
            task_data["quality_saved_ep_keys"] = set(round_saved_ep_keys)
            is_active_link = bool(active_url) and url == active_url
            task_data["startfid"] = original_startfid if is_active_link else ""
            if total > 1:
                log.set_stage("execute_drama")
                log.section(f"分享链接 {index}/{total}")
                log.line(f"链接: {url}")
                if original_startfid and not is_active_link:
                    log.line("说明: 非主链接不应用起始文件（startfid 仅对主链接有效）")
            try:
                tree = self._execute_drama_task(adapter, task_data, log)
            except SkipTask:
                raise
            except Exception as exc:
                stage = log.stage or "unknown"
                message = str(exc).strip() or type(exc).__name__
                last_exc, last_stage, last_message = exc, stage, message
                if stage in SHARE_LINK_STAGES and persist_links:
                    try:
                        self._write_with_session(
                            lambda db: mark_link_status(
                                db, task_id, url, status=STATUS_INVALID, reason=f"阶段={stage}：{message}"
                            )
                        )
                    except Exception:
                        logger.warning("标记失效链接状态失败 task_id=%s url=%s", task_id, url)
                    if url not in previously_invalid:
                        newly_invalid_links.append({"url": url, "reason": f"阶段={stage}：{message}"})
                log.line(f"FAIL: 阶段={stage} {message}")
                if index < total:
                    log.line("继续处理下一条链接")
                continue

            ok_count += 1
            trees.append(tree)
            if isinstance(getattr(tree, "_quality_state", None), dict):
                task_data["quality_state"] = getattr(tree, "_quality_state")
            for epk in (getattr(tree, "_quality_saved_ep_keys", None) or ()):
                epk_str = str(epk or "").strip()
                if epk_str:
                    round_saved_ep_keys.add(epk_str)
            count = int(getattr(tree, "_transfer_count", 0) or 0)
            transfer_total += count
            for item in (getattr(tree, "_changed_relative_dirs", None) or []):
                if item not in changed_dirs:
                    changed_dirs.append(item)
            raw_entries = getattr(tree, "_transferred_history_entries", None)
            if isinstance(raw_entries, list):
                history_entries.extend(raw_entries)
            if total > 1:
                log.line(f"OK: 本链接新增 {count} 个文件")
                summaries.append(f"【链接 {index}/{total}】{url}\n{str(tree)}")
            if persist_links:
                try:
                    self._write_with_session(lambda db: mark_link_status(db, task_id, url, status=STATUS_OK))
                except Exception:
                    logger.warning("标记可用链接状态失败 task_id=%s url=%s", task_id, url)

        # 在 not trees 提前抛异常之前先落存，使「全部链接失败」的执行也能带上失效链接明细
        setattr(task, "_runtime_invalid_links", newly_invalid_links)
        setattr(task, "_runtime_link_total", total)
        setattr(task, "_runtime_link_ok_count", ok_count)

        if not trees:
            log.set_stage(last_stage or "execute_drama")
            raise last_exc if last_exc is not None else RuntimeError("没有可用的分享链接")

        if total > 1:
            log.set_stage("execute_drama")
            log.section("多链接汇总")
            log.line(f"链接数: {total}  成功: {ok_count}  失败: {total - ok_count}")
            log.line(f"本次新增文件合计: {transfer_total}")
            if last_message and ok_count < total:
                log.line(f"最后一条失败原因: 阶段={last_stage} {last_message}")

        # 以首个成功的 tree 为载体，合并全部链接的结果，
        # 使下游（插件触发、通知、lsdir 定向刷新、联动同步、转存历史）拿到的是汇总结果
        merged = trees[0]
        setattr(merged, "_transfer_count", transfer_total)
        setattr(merged, "_changed_relative_dirs", changed_dirs)
        if history_entries:
            setattr(merged, "_transferred_history_entries", history_entries)
        if len(summaries) > 1:
            setattr(merged, "_combined_summary", "\n\n".join(summaries))
        merged_partial_reason = next((getattr(t, "_partial_reason", None) for t in trees if getattr(t, "_partial_reason", None)), None)
        merged_partial_message = next((getattr(t, "_partial_message", None) for t in trees if getattr(t, "_partial_message", None)), None)
        merged_missing_episodes: list[str] = []
        merged_risk_count = 0
        merged_risk_names: list[str] = []
        merged_waiting_ep_keys: set[str] = set()
        merged_saved_ep_keys: set[str] = set(round_saved_ep_keys)
        merged_quality_dirty = False
        merged_quality_state = None
        merged_upgrade_count = 0
        merged_upgraded_details: list[dict[str, Any]] = []
        for t in trees:
            for ep in (getattr(t, "_missing_episodes", None) or []):
                if ep not in merged_missing_episodes:
                    merged_missing_episodes.append(ep)
            merged_risk_count += int(getattr(t, "_risk_file_count", 0) or 0)
            for rn in (getattr(t, "_risk_file_names", None) or []):
                if rn not in merged_risk_names:
                    merged_risk_names.append(rn)
            for wk in (getattr(t, "_quality_waiting_ep_keys", None) or ()):
                wk_str = str(wk or "").strip()
                if wk_str:
                    merged_waiting_ep_keys.add(wk_str)
            for sk in (getattr(t, "_quality_saved_ep_keys", None) or ()):
                sk_str = str(sk or "").strip()
                if sk_str:
                    merged_saved_ep_keys.add(sk_str)
            if bool(getattr(t, "_quality_state_dirty", False)):
                merged_quality_dirty = True
            if isinstance(getattr(t, "_quality_state", None), dict):
                merged_quality_state = getattr(t, "_quality_state")
            merged_upgrade_count += int(getattr(t, "_quality_upgrade_count", 0) or 0)
            raw_up = getattr(t, "_quality_upgraded_details", None)
            if isinstance(raw_up, list):
                merged_upgraded_details.extend(raw_up)
        effective_merged_waiting = merged_waiting_ep_keys - merged_saved_ep_keys
        merged_quality_waiting = len(effective_merged_waiting)
        if isinstance(merged_quality_state, dict) and merged_saved_ep_keys:
            from app.services.drama_quality_policy import prune_quality_state

            merged_quality_state = prune_quality_state(
                merged_quality_state,
                saved_ep_keys=merged_saved_ep_keys,
                now_utc=task_data.get("quality_now_utc"),
            )
        setattr(merged, "_partial_reason", merged_partial_reason)
        setattr(merged, "_partial_message", merged_partial_message)
        setattr(merged, "_missing_episodes", merged_missing_episodes)
        setattr(merged, "_risk_file_count", merged_risk_count)
        setattr(merged, "_risk_file_names", merged_risk_names)
        setattr(merged, "_quality_waiting_count", merged_quality_waiting)
        setattr(merged, "_quality_waiting_ep_keys", sorted(effective_merged_waiting))
        setattr(merged, "_quality_saved_ep_keys", sorted(merged_saved_ep_keys))
        setattr(merged, "_quality_state_dirty", merged_quality_dirty)
        setattr(merged, "_quality_upgrade_count", merged_upgrade_count)
        setattr(merged, "_quality_upgraded_details", merged_upgraded_details)
        if merged_quality_state is not None:
            setattr(merged, "_quality_state", merged_quality_state)
        return merged

    def _attach_link_runtime_meta(self, execution: Any, task: Any) -> None:
        """把多链接与画质等待/洗版运行明细搬到 execution，供通知层（build_task_section）读取。"""
        raw = getattr(task, "_runtime_invalid_links", None)
        setattr(execution, "_invalid_links", list(raw) if isinstance(raw, list) else [])
        setattr(execution, "_link_total", int(getattr(task, "_runtime_link_total", 0) or 0))
        setattr(execution, "_link_ok_count", int(getattr(task, "_runtime_link_ok_count", 0) or 0))
        rt_tree = getattr(task, "_runtime_tree", None)
        waiting_count = int(getattr(rt_tree, "_quality_waiting_count", 0) or 0) if rt_tree is not None else 0
        waiting_eps = list(getattr(rt_tree, "_quality_waiting_ep_keys", None) or []) if rt_tree is not None else []
        upgrade_count = int(getattr(rt_tree, "_quality_upgrade_count", 0) or 0) if rt_tree is not None else 0
        raw_upgrades = getattr(rt_tree, "_quality_upgraded_details", None) if rt_tree is not None else None
        upgraded_details = [dict(x) for x in raw_upgrades if isinstance(x, dict)] if isinstance(raw_upgrades, list) else []
        deadlines: dict[str, str] = {}
        q_state = getattr(rt_tree, "_quality_state", None) if rt_tree is not None else None
        if isinstance(q_state, dict):
            pending_map = q_state.get("pending_episodes")
            if isinstance(pending_map, dict):
                for ep_k, entry in pending_map.items():
                    if isinstance(entry, dict) and entry.get("wait_deadline"):
                        deadlines[str(ep_k)] = str(entry.get("wait_deadline"))
        setattr(execution, "_quality_waiting_count", waiting_count)
        setattr(execution, "_quality_waiting_ep_keys", waiting_eps)
        setattr(execution, "_quality_upgrade_count", upgrade_count)
        setattr(execution, "_quality_upgraded_details", upgraded_details)
        setattr(execution, "_quality_pending_deadlines", deadlines)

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
    ) -> TaskExecution:
        """运行任务入口：统一在成功/异常出口写入运行审计，并按账号/目录接入写协调锁（v2.42.0）。"""
        from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

        log = log or ExecutionLog()
        raw_acc_name = str(getattr(task, "account_name", None) or "").strip()
        if not raw_acc_name:
            try:
                from app.services.drive_accounts import account_sort_key

                drive_hint = self._detect_drive_type_for_task(task) if hasattr(self, "_detect_drive_type_for_task") else None

                def _resolve_default_acc(rdb: Session) -> str:
                    q = select(DriveAccount).where(DriveAccount.enabled.is_(True))
                    if drive_hint:
                        q = q.where(DriveAccount.drive_type == drive_hint)
                    candidates = sorted(rdb.execute(q).scalars().all(), key=account_sort_key)
                    return str(candidates[0].name or "").strip() if candidates else ""

                # P1-3 (M-15): 兼容 TaskExecutor(db=None)，避免默认账号写锁键退化为 "cloud:__default__"
                if self.db is not None:
                    raw_acc_name = _resolve_default_acc(self.db)
                else:
                    raw_acc_name = self._read_with_session(_resolve_default_acc)
            except Exception as acc_exc:
                logger.debug("task_executor resolve default account_name skipped: %s", acc_exc)
        acc_key = normalize_account_key(raw_acc_name or None, is_local=False)
        save_dir = str(getattr(task, "savepath", "") or "/")
        try:
            with acquire_account_write(
                acc_key,
                paths=[save_dir],
                owner=f"drama:{getattr(task, 'taskname', '') or getattr(task, 'id', '')}",
                wait_seconds=120.0,
            ):
                execution = self._run_task_body(
                    task,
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

    def _run_task_body(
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
        force_bypass_quality_wait: bool = False,
        quality_now_utc: datetime | None = None,
    ) -> TaskExecution:
        if not task.enabled:
            raise bad_request('TASK_DISABLED', '任务已禁用')

        log = log or ExecutionLog()
        log.set_stage("start")
        log.section("程序开始")
        log.line(f"执行时间: {log.started_at.strftime('%Y-%m-%d %H:%M:%S')}")
        log.line(f"任务名称: {task.taskname}")
        log.line(f"分享链接: {task.shareurl}")
        log.line(f"保存路径: {task.savepath}")
        log.line("")

        if not defer_plugins:
            try:
                self._write_with_session(lambda pdb: sync_plugin_definitions(pdb))
            except Exception as exc:
                logger.debug("task_executor sync_plugin_definitions skipped: %s", exc)
        external_manager = account_manager is not None
        if account_manager is None:
            account_manager = self._read_with_session(lambda db: DatabaseAccountManager(db))
        task_data = self._task_to_dict(task)
        try:
            from app.services.magic_regex import get_enabled_magic_regex_map

            task_data["magic_regex"] = self._read_with_session(lambda db: get_enabled_magic_regex_map(db))
        except Exception:
            task_data["magic_regex"] = {}

        try:
            from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

            cfg = self._read_with_session(lambda db: get_tmdb_runtime_config(get_or_create_tmdb_setting(db)))
            task_data["disable_guessit_tmdb_fallback_rename"] = bool(cfg.get("disable_guessit_tmdb_fallback_rename") or False)
            task_data["guessit_tmdb_tv_rename_template"] = str(cfg.get("guessit_tmdb_tv_rename_template") or "").strip()
            task_data["guessit_tmdb_movie_rename_template"] = str(cfg.get("guessit_tmdb_movie_rename_template") or "").strip()
        except Exception:
            task_data["disable_guessit_tmdb_fallback_rename"] = False
            task_data["guessit_tmdb_tv_rename_template"] = ""
            task_data["guessit_tmdb_movie_rename_template"] = ""

        try:
            save_rule_config = self._read_with_session(lambda db: get_save_rule_runtime_config(db))
            task_data["skip_transferred_history_enabled"] = bool(save_rule_config.get("enable_skip_transferred_history") or False)
        except Exception:
            task_data["skip_transferred_history_enabled"] = False
        task_data["transferred_history"] = _normalize_transferred_history(task_data.get("transferred_history"))

        # 同步监控整理的全局综艺集号与加更/衍生版策略（支持单任务 extra 覆写）及单任务自定义命名模板方案（v2.60.1）
        extra_cfg = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
        custom_tpl_id = str(extra_cfg.get("custom_naming_template_id") or "").strip()
        try:
            from app.services import system_settings as _sys_settings
            from app.services.monitor_organize.identify_words import get_global_identify_words

            global_v_mode, global_v_extra_pol, global_v_extra_kws, global_id_rules, custom_tpl = self._read_with_session(
                lambda db: (
                    _sys_settings.get_variety_episode_mode(db),
                    *_sys_settings.get_variety_extra_config(db),
                    get_global_identify_words(db),
                    _sys_settings.resolve_custom_naming_template(db, custom_tpl_id) if custom_tpl_id else None,
                )
            )
            if isinstance(custom_tpl, dict):
                if str(custom_tpl.get("tv_template") or "").strip():
                    task_data["guessit_tmdb_tv_rename_template"] = str(custom_tpl["tv_template"]).strip()
                if str(custom_tpl.get("movie_template") or "").strip():
                    task_data["guessit_tmdb_movie_rename_template"] = str(custom_tpl["movie_template"]).strip()
            task_data["variety_episode_mode"] = str(extra_cfg.get("variety_episode_mode") or "").strip() or global_v_mode
            task_data["variety_extra_policy"] = str(extra_cfg.get("variety_extra_policy") or "").strip() or global_v_extra_pol
            raw_task_kws = extra_cfg.get("variety_extra_keywords")
            task_data["variety_extra_keywords"] = list(raw_task_kws) if isinstance(raw_task_kws, list) and raw_task_kws else list(global_v_extra_kws or [])
            task_data["global_identify_rules"] = list(global_id_rules or [])
        except Exception as v_exc:
            logger.debug("load variety rename policy for drama task failed: %s", v_exc)
            task_data["variety_episode_mode"] = str(extra_cfg.get("variety_episode_mode") or "per_period")
            task_data["variety_extra_policy"] = str(extra_cfg.get("variety_extra_policy") or "same_season")
            task_data["variety_extra_keywords"] = []
            task_data["global_identify_rules"] = []

        from app.services.monitor_organize.episode_seq import normalize_exclude_keywords

        task_data["exclude_keywords"] = normalize_exclude_keywords(extra_cfg.get("exclude_keywords"))
        raw_skip_unmatched = extra_cfg.get("tmdb_season_skip_unmatched")
        task_data["tmdb_season_skip_unmatched"] = raw_skip_unmatched if isinstance(raw_skip_unmatched, bool) else False

        # F-078 + v2.40.0: 收集目标媒体库（含任务多账号优先级全部账号）已入库的集/期签名，避免换盘/重命名后重复转存
        if extra_cfg.get("dedup_library_episodes", True) is not False:
            try:
                from app.services.library_episode_dedup import collect_library_existing_episodes

                pref_accs = [
                    str(x or "").strip()
                    for x in (extra_cfg.get("preferred_accounts") if isinstance(extra_cfg.get("preferred_accounts"), list) else [])
                    if str(x or "").strip()
                ]
                task_data["library_existing_episodes"] = self._read_with_session(
                    lambda db: collect_library_existing_episodes(
                        db,
                        account_name=task_data.get("account_name"),
                        account_names=pref_accs or None,
                        taskname=str(task_data.get("taskname") or ""),
                        tmdb_series_title=task_data.get("tmdb_series_title"),
                        tmdb_id=task_data.get("tmdb_id"),
                        media_type=task_data.get("tmdb_media_type"),
                    )
                )
            except Exception as exc:
                logger.debug("task_executor collect library_existing_episodes failed: %s", exc)
                task_data["library_existing_episodes"] = set()
        else:
            task_data["library_existing_episodes"] = set()

        # v2.59.0 Stage 1: 解析三层继承画质策略并装载 quality_state（零外网 I/O）
        try:
            from app.models.tmdb_media_cache import TMDBMediaCache
            from app.services.drama_quality_policy import normalize_quality_state, resolve_effective_quality_policy
            from app.services.system_settings import get_drama_quality_policy

            def _load_quality_inputs(rdb: Session) -> tuple[dict[str, Any], Any]:
                g_pol = get_drama_quality_policy(rdb)
                genres_val = None
                tid_q = int(task_data.get("tmdb_id") or 0)
                mt_q = str(task_data.get("tmdb_media_type") or "").strip().lower()
                if tid_q > 0 and mt_q in ("tv", "movie"):
                    raw_tp = (
                        rdb.execute(
                            select(TMDBMediaCache.payload_json)
                            .where(TMDBMediaCache.media_type == mt_q, TMDBMediaCache.tmdb_id == tid_q)
                            .order_by(TMDBMediaCache.updated_at.desc())
                            .limit(1)
                        )
                        .scalars()
                        .first()
                    )
                    if raw_tp:
                        try:
                            parsed_tp = json.loads(raw_tp)
                            if isinstance(parsed_tp, dict):
                                genres_val = parsed_tp.get("genres")
                        except (TypeError, ValueError) as tp_exc:
                            logger.debug("task_executor parse tmdb genres skipped: %s", tp_exc)
                return g_pol, genres_val

            g_quality_policy, tmdb_genres_for_quality = self._read_with_session(_load_quality_inputs)
            eff_quality_policy = resolve_effective_quality_policy(
                g_quality_policy,
                task_or_data=task_data,
                tmdb_genres=tmdb_genres_for_quality,
            )
            task_data["task_id"] = int(getattr(task, "id", 0) or 0)
            task_data["effective_quality_policy"] = eff_quality_policy
            task_data["quality_state"] = normalize_quality_state(extra_cfg.get("quality_state"))
            task_data["force_bypass_quality_wait"] = bool(force_bypass_quality_wait)
            task_data["manual_full_upgrade"] = bool(extra_cfg.get("manual_full_upgrade"))
            if quality_now_utc is not None:
                task_data["quality_now_utc"] = quality_now_utc

            # v2.59.0 Stage 2: 洗版模式下装载带画质与体积元数据的库内集数索引（零额外外网调用）
            if (
                extra_cfg.get("dedup_library_episodes", True) is not False
                and eff_quality_policy.enabled
                and eff_quality_policy.mode in ("upgrade", "wait_then_upgrade")
            ):
                try:
                    from app.services.library_episode_dedup import collect_library_existing_episodes_detailed

                    pref_accs_q = [
                        str(x or "").strip()
                        for x in (extra_cfg.get("preferred_accounts") if isinstance(extra_cfg.get("preferred_accounts"), list) else [])
                        if str(x or "").strip()
                    ]
                    task_data["library_existing_episodes_detailed"] = self._read_with_session(
                        lambda db: collect_library_existing_episodes_detailed(
                            db,
                            account_name=task_data.get("account_name"),
                            account_names=pref_accs_q or None,
                            taskname=str(task_data.get("taskname") or ""),
                            tmdb_series_title=task_data.get("tmdb_series_title"),
                            tmdb_id=task_data.get("tmdb_id"),
                            media_type=task_data.get("tmdb_media_type"),
                        )
                    )
                except Exception as det_exc:
                    logger.debug("task_executor collect library_existing_episodes_detailed failed: %s", det_exc)
                    task_data["library_existing_episodes_detailed"] = {}
            else:
                task_data["library_existing_episodes_detailed"] = {}
        except Exception as qp_exc:
            logger.debug("task_executor load drama_quality_policy failed: %s", qp_exc)
            task_data["effective_quality_policy"] = None
            task_data["quality_state"] = {}
            task_data["library_existing_episodes_detailed"] = {}
            task_data["force_bypass_quality_wait"] = bool(force_bypass_quality_wait)
            task_data["manual_full_upgrade"] = False

        if str(getattr(task, "task_type", "") or "") == "drama":
            extra = task_data.get("extra") or {}
            runweek_mode = str(extra.get("runweek_mode") or "manual").strip().lower()
            tmdb_id = int(task_data.get("tmdb_id") or 0)
            tmdb_media_type = str(task_data.get("tmdb_media_type") or "").strip().lower()
            task_data["tmdb_configured"] = False
            task_data["tmdb_update_weekdays"] = []
            task_data["tmdb_episode_weekdays"] = []
            if runweek_mode == "auto" and tmdb_id > 0 and tmdb_media_type == "tv":
                try:
                    from app.services.tmdb_cache import get_tmdb_detail_cached

                    configured, _detail, update_weekdays, episode_weekdays, _row = self._read_with_session(
                        lambda db: get_tmdb_detail_cached(db, media_type="tv", tmdb_id=tmdb_id)
                    )
                    task_data["tmdb_configured"] = bool(configured)
                    task_data["tmdb_update_weekdays"] = update_weekdays or []
                    task_data["tmdb_episode_weekdays"] = episode_weekdays or []
                except Exception:
                    task_data["tmdb_configured"] = False
                    task_data["tmdb_update_weekdays"] = []
                    task_data["tmdb_episode_weekdays"] = []

            # 前置调度检查：不满足调度条件时直接跳过，不再初始化账号/插件/适配器
            log.set_stage("validate_schedule")
            log.section("验证调度条件")
            schedule_skip_reason = evaluate_drama_schedule_skip_reason(task_data, line=log.line)
            if schedule_skip_reason:
                logger.info(
                    "任务前置调度检查跳过 task_id=%s task_uid=%s reason=%s",
                    int(getattr(task, "id", 0) or 0),
                    str(getattr(task, "task_uid", "") or ""),
                    schedule_skip_reason,
                )
                log.set_stage("end")
                log.section("程序结束")
                finished_at_local = datetime.now(timezone.utc).replace(tzinfo=None)
                duration_s = (finished_at_local - log.started_at).total_seconds()
                log.line("状态: skipped")
                log.line(f"运行时长: {duration_s:.2f}s")
                execution = TaskExecution(
                    task_id=int(getattr(task, "id", 0) or 0),
                    status='skipped',
                    started_at=log.started_at,
                    finished_at=finished_at_local,
                    message=f"阶段=validate_schedule：{schedule_skip_reason}",
                    stage="validate_schedule",
                    run_log=log.render(),
                    adapter_snapshot=json.dumps({}, ensure_ascii=False),
                    plugins_snapshot=json.dumps([], ensure_ascii=False),
                )
                if not persist_execution:
                    execution.id = 0
                    return execution
                self._persist_execution_detached(execution)
                return execution
            task_data["schedule_prechecked"] = True

        if not bool(task_data.get("disable_guessit_tmdb_fallback_rename")):
            tmdb_id = int(task_data.get("tmdb_id") or 0)
            tmdb_media_type = str(task_data.get("tmdb_media_type") or "").strip().lower()
            if tmdb_id > 0 and tmdb_media_type in {"movie", "tv"}:
                try:
                    from app.services.tmdb_cache import get_tmdb_detail_cached

                    configured, detail, _weekdays, _episode_weekdays, _row = self._read_with_session(
                        lambda db: get_tmdb_detail_cached(db, media_type=tmdb_media_type, tmdb_id=tmdb_id)
                    )
                    if configured and isinstance(detail, dict):
                        task_data["tmdb_series_title"] = detail.get("name") if tmdb_media_type == "tv" else detail.get("title")
                        if tmdb_media_type == "tv":
                            raw_seasons = detail.get("seasons")
                            task_data["tmdb_tv_seasons"] = raw_seasons if isinstance(raw_seasons, list) else None
                            raw_seasons_full = detail.get("seasons_full")
                            task_data["tmdb_tv_seasons_full"] = raw_seasons_full if isinstance(raw_seasons_full, list) else None
                        if tmdb_media_type == "movie":
                            rd = str(detail.get("release_date") or "").strip()
                            if len(rd) >= 4 and rd[:4].isdigit():
                                task_data["tmdb_year"] = int(rd[:4])
                    else:
                        task_data["tmdb_series_title"] = None
                except Exception:
                    task_data["tmdb_series_title"] = None
            else:
                task_data["tmdb_series_title"] = None
        if init_account_for_task:
            account_manager.init_for_tasks([task_data])
        default_adapter = account_manager.get_default_adapter()
        plugins = []
        is_drama_task = str(task_data.get("task_type") or "drama").strip().lower() in ("drama", "generic", "")
        should_defer_plugins = bool(defer_plugins) or is_drama_task
        should_run_drama_plugins = bool(allow_drama_plugins) or not bool(defer_plugins)
        if not should_defer_plugins:
            log.set_stage("load_plugins")
            plugins = self._write_with_session(lambda db: PluginRegistry(db).load_active_plugins())
            if plugins:
                # log.line("启用插件: " + ", ".join([p["definition"].plugin_key for p in plugins]))
                for item in plugins:
                    definition = item.get("definition")
                    config = item.get("config")
                    instance = item.get("instance")
                    key = plugin_key_from_definition(definition)
                    rs = _plugin_meta_value(config, "runtime_status", None)
                    err = _plugin_meta_value(config, "last_error", None)
                    active = bool(getattr(instance, "is_active", False))
                    meta = []
                    if rs:
                        meta.append(f"status={rs}")
                    meta.append(f"is_active={'Y' if active else 'N'}")
                    if err:
                        meta.append(f"error={str(err)}")
                    # log.line(f"- {key} " + " ".join(meta))
            else:
                log.line("启用插件: (无)")
            log.set_stage("plugin_task_before")
            # log.section("插件前置")
            task_list = PluginHookRunner.task_before(plugins, [task_data], default_adapter, emit_line=log.line)
            task_data = task_list[0] if task_list else task_data
        adapter = account_manager.get_adapter_for_task(task_data)
        if adapter is None and external_manager:
            try:
                fallback_manager = self._read_with_session(lambda db: DatabaseAccountManager(db))
                fallback_manager.init_for_tasks([task_data])
                account_manager = fallback_manager
                adapter = account_manager.get_adapter_for_task(task_data)
            except Exception:
                adapter = None
        started_at = datetime.now(timezone.utc).replace(tzinfo=None)
        task_id = int(getattr(task, "id", 0) or 0)
        snapshot_row_id: int | None = None

        if adapter is None:
            init_err_fn = getattr(account_manager, "get_last_init_error", None)
            last_err = init_err_fn(task_data) if callable(init_err_fn) else None
            fail_msg = f"没有可用的驱动账号（{last_err}）" if last_err else "没有可用的驱动账号"
            log.set_stage("select_account")
            log.section("验证账户")
            log.line(f"FAIL: {fail_msg}")
            log.set_stage("end")
            execution = TaskExecution(
                task_id=task_id,
                status='failed',
                started_at=started_at,
                finished_at=datetime.now(timezone.utc).replace(tzinfo=None),
                message=fail_msg,
                stage=log.stage,
                run_log=log.render(),
                adapter_snapshot=json.dumps({}, ensure_ascii=False),
                plugins_snapshot=json.dumps([], ensure_ascii=False),
            )
            if not persist_execution:
                execution.id = 0
                return execution
            self._persist_execution_detached(execution)
            return execution

        from app.services import account_selector

        def _run_transfer_with_adapter(active_adapter):
            if not getattr(active_adapter, 'is_active', False):
                active_adapter.init()
            active_acc_name = str(
                getattr(active_adapter, "account_name", None)
                or task_data.get("account_name")
                or ""
            ).strip()
            active_drive_type = str(getattr(active_adapter, "DRIVE_TYPE", "") or "").strip().lower()
            active_acc_id: int | None = None
            if active_acc_name:
                try:
                    acc_row = self._read_with_session(
                        lambda db: db.execute(
                            select(DriveAccount.id, DriveAccount.drive_type).where(DriveAccount.name == active_acc_name)
                        ).first()
                    )
                    if acc_row is not None:
                        active_acc_id = int(acc_row[0])
                        if acc_row[1]:
                            active_drive_type = str(acc_row[1]).strip().lower()
                except Exception as acc_id_exc:
                    logger.debug("task_executor resolve runtime account id skipped acc=%s: %s", active_acc_name, acc_id_exc)
            task_data["_runtime_account_id"] = active_acc_id
            task_data["_runtime_account_name"] = active_acc_name
            task_data["_runtime_drive_type"] = active_drive_type
            log.line(f"OK: 账户 '{getattr(active_adapter, 'nickname', '')}' ({getattr(active_adapter, 'DRIVE_TYPE', '')}) 已就绪")
            # R2-20: 无论 task_type 为 drama 还是 generic（兼容旧任务与 API/脚本建任务），
            # 均走真实转存链路，不再落入仅做 get_detail() 建树的空转分支。
            tt_norm = str(task_data.get("task_type") or "drama").strip().lower()
            if tt_norm in ("drama", "generic", ""):
                log.set_stage("execute_drama" if tt_norm == "drama" else "execute_generic")
                log.section("转存任务")
                res_tree = self._execute_drama_all_links(
                    task=task,
                    task_data=task_data,
                    adapter=active_adapter,
                    log=log,
                    persist_execution=persist_execution,
                )
                self._persist_transferred_history(task=task, tree=res_tree)
                if persist_execution:
                    self._persist_quality_state(task=task, tree=res_tree, now_utc=quality_now_utc)
            else:
                log.set_stage("execute_generic")
                log.section("转存任务")
                res_tree = self._execute_with_adapter(active_adapter, task_data)
            return tt_norm, res_tree

        selected_account_name = str(getattr(adapter, "account_name", None) or getattr(adapter, "nickname", "") or "").strip()
        try:
            if getattr(task, "shareurl_ban", None):
                log.set_stage("shareurl_ban")
                log.section("任务封禁")
                log.line(f"跳过: {str(getattr(task, 'shareurl_ban', '') or '').strip()}")
                raise SkipTask(f"分享链接异常已封禁：{str(getattr(task, 'shareurl_ban', '') or '').strip()}")
            log.set_stage("validate_account")
            log.section("验证账户")
            try:
                with account_selector.acquire_inflight(selected_account_name):
                    task_type_norm, tree = _run_transfer_with_adapter(adapter)
                account_selector.record_outcome(selected_account_name, ok=True)
            except Exception as first_exc:
                err_kind = account_selector.is_account_level_error(first_exc)
                if not err_kind or isinstance(first_exc, SkipTask):
                    raise
                account_selector.record_outcome(selected_account_name, ok=False, error_kind=err_kind)
                backup_adapter = None
                try:
                    backup_adapter = account_manager.get_adapter_for_task(
                        task_data,
                        exclude={selected_account_name} if selected_account_name else None,
                    )
                except TypeError:
                    backup_adapter = None
                backup_name = str(getattr(backup_adapter, "account_name", None) or getattr(backup_adapter, "nickname", "") or "").strip() if backup_adapter is not None else ""
                if backup_adapter is None or (backup_name and backup_name == selected_account_name):
                    raise
                log.line(
                    f"FAILOVER: 账号 '{selected_account_name}' 出现账号级异常（{err_kind}），自动切换备用账号 '{backup_name}' 重试一次"
                )
                adapter = backup_adapter
                selected_account_name = backup_name
                try:
                    with account_selector.acquire_inflight(selected_account_name):
                        task_type_norm, tree = _run_transfer_with_adapter(adapter)
                    account_selector.record_outcome(selected_account_name, ok=True)
                except Exception as second_exc:
                    second_kind = account_selector.is_account_level_error(second_exc)
                    if second_kind:
                        account_selector.record_outcome(selected_account_name, ok=False, error_kind=second_kind)
                    raise
            has_new_files = False
            if task_type_norm in ("drama", "generic", ""):
                transfer_count = None
                if hasattr(tree, "_transfer_count"):
                    try:
                        transfer_count = int(getattr(tree, "_transfer_count") or 0)
                    except Exception:
                        transfer_count = 0
                if transfer_count is None:
                    try:
                        transfer_count = int(getattr(tree, "size", lambda: 0)() > 1)
                    except Exception:
                        transfer_count = 0
                has_new_files = bool(transfer_count)
            if keep_runtime_tree:
                setattr(task, "_runtime_tree", tree)
            setattr(task, "_runtime_task_data", task_data)
            setattr(task, "_runtime_adapter", adapter)
            setattr(task, "_runtime_has_new_files", has_new_files)

            # 原生自动云解压（zip / rar / 7z）：无需手动启用旧插件，只要追剧任务开启自动解压即自动执行
            _addition_cfg = task_data.get("addition") if isinstance(task_data.get("addition"), dict) else {}
            _unarchive_cfg = _addition_cfg.get("auto_unarchive") if isinstance(_addition_cfg.get("auto_unarchive"), dict) else {}
            _extra_cfg = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
            if has_new_files and (bool(_unarchive_cfg.get("enable")) or bool(_extra_cfg.get("auto_unzip"))):
                log.set_stage("auto_unarchive")
                log.section("自动云解压")
                try:
                    from app.extensions.plugins.auto_unarchive import Auto_unarchive

                    unarchiver = Auto_unarchive(global_enable=False, max_concurrent=3)
                    task_data = unarchiver.run(task_data, account=adapter, tree=tree, emit_line=log.line) or task_data
                except Exception as unarchive_exc:
                    logger.warning("任务自动云解压失败 task_id=%s err=%s", task_id, unarchive_exc)
                    log.line(f"WARN: 自动云解压失败 err={str(unarchive_exc).strip() or type(unarchive_exc).__name__}")

            if not defer_plugins:
                if is_drama_task and should_run_drama_plugins:
                    if not has_new_files:
                        log.set_stage("plugin_run")
                        log.section("插件执行")
                        log.line("跳过: 本次无新增文件")
                    else:
                        log.set_stage("load_plugins")
                        plugins = self._write_with_session(lambda db: PluginRegistry(db).load_active_plugins())
                        log.set_stage("plugin_run")
                        log.section("插件执行")
                        if not plugins:
                            log.line("无可执行插件")
                        else:
                            for item in plugins:
                                definition = item.get("definition")
                                instance = item.get("instance")
                                key = plugin_key_from_definition(definition)
                                if not bool(getattr(instance, "is_active", False)):
                                    log.line(f"SKIP: {key}（is_active=false）")
                                    continue
                                if not hasattr(instance, "run"):
                                    log.line(f"SKIP: {key}（缺少 run）")
                                    continue
                                log.line(f"RUN: {key}")
                        task_data = PluginHookRunner.run(plugins, task_data, adapter, tree, emit_line=log.line)
                        log.set_stage("plugin_task_after")
                        log.section("插件收尾")
                        log.line("说明: task_after 为可选钩子，缺少 task_after 不影响插件在“插件执行(run)”阶段运行。")
                        if plugins:
                            for item in plugins:
                                definition = item.get("definition")
                                instance = item.get("instance")
                                key = plugin_key_from_definition(definition)
                                if not bool(getattr(instance, "is_active", False)):
                                    log.line(f"SKIP: {key}（is_active=false）")
                                    continue
                                if not hasattr(instance, "task_after"):
                                    log.line(f"INFO: {key}（无 task_after）")
                                    continue
                                log.line(f"RUN: {key}（task_after）")
                        PluginHookRunner.task_after(plugins, [task_data], default_adapter or adapter, emit_line=log.line)
                elif not is_drama_task:
                    log.set_stage("plugin_run")
                    log.section("插件执行")
                    if not plugins:
                        log.line("无可执行插件")
                    else:
                        for item in plugins:
                            definition = item.get("definition")
                            instance = item.get("instance")
                            key = plugin_key_from_definition(definition)
                            if not bool(getattr(instance, "is_active", False)):
                                # log.line(f"SKIP: {key}（is_active=false）")
                                continue
                            if not hasattr(instance, "run"):
                                log.line(f"SKIP: {key}（缺少 run）")
                                continue
                            log.line(f"RUN: {key}")
                    task_data = PluginHookRunner.run(plugins, task_data, adapter, tree, emit_line=log.line)
                    log.set_stage("plugin_task_after")
                    log.section("插件收尾")
                    log.line("说明: task_after 为可选钩子，缺少 task_after 不影响插件在“插件执行(run)”阶段运行。")
                    if plugins:
                        for item in plugins:
                            definition = item.get("definition")
                            instance = item.get("instance")
                            key = plugin_key_from_definition(definition)
                            if not bool(getattr(instance, "is_active", False)):
                                # log.line(f"SKIP: {key}（task_after, is_active=false）")
                                continue
                            if not hasattr(instance, "task_after"):
                                log.line(f"INFO: {key}（无 task_after）")
                                continue
                            log.line(f"RUN: {key}（task_after）")
                    PluginHookRunner.task_after(plugins, [task_data], default_adapter or adapter, emit_line=log.line)
            if str(task_data.get("task_type") or "") == "drama" and self._read_with_session(
                lambda db: is_115_auto_update_task(db, db.get(Task, task_id), respect_toggle=True) if db.get(Task, task_id) is not None else False
            ):
                log.set_stage("shareurl_autoupdate_after")
                log.section("自动换链")
                try:
                    update_result = self._write_with_session(
                        lambda db: resolve_drama_shareurl_update(db, db.get(Task, task_id), respect_toggle=True)
                        if db.get(Task, task_id) is not None
                        else {"updated": False, "checked": False, "reason": "任务不存在"}
                    )
                    if bool(update_result.get("updated")):
                        season = update_result.get("season")
                        episode = update_result.get("episode")
                        se = ""
                        if season is not None and episode is not None:
                            se = f" S{int(season):02d}E{int(episode):02d}"
                        log.line(
                            "OK: 自动换链成功"
                            f"{se} old={str(update_result.get('old_shareurl') or '').strip()}"
                            f" new={str(update_result.get('new_shareurl') or '').strip()}"
                        )
                    elif bool(update_result.get("checked")):
                        reason = str(update_result.get("reason") or "未找到更高集数链接")
                        detail = update_result.get("reason_detail")
                        if isinstance(detail, dict) and detail:
                            log.line(f"跳过: {reason}")
                        else:
                            log.line(f"跳过: {reason}")
                    else:
                        log.line(f"跳过: {str(update_result.get('reason') or '当前任务不满足自动换链条件')}")
                except Exception as exc:
                    logger.warning(
                        "任务执行后自动换链失败 task_id=%s task_uid=%s err=%s",
                        task_id,
                        str(getattr(task, "task_uid", "") or ""),
                        str(exc),
                    )
                    log.line(f"WARN: 自动换链失败 err={str(exc).strip() or type(exc).__name__}")
            if persist_execution and task_id > 0:
                try:
                    snapshot_row_id = self._capture_snapshot_outside_main_session(
                        task=task,
                        task_data=task_data,
                        adapter=adapter,
                        log=log,
                    )
                except Exception:
                    snapshot_row_id = None
            if has_new_files:
                try:
                    self._trigger_targeted_lsdir_refresh(
                        task=task,
                        task_data=task_data,
                        adapter=adapter,
                        tree=tree,
                        log=log,
                    )
                except Exception as exc:
                    logger.warning(
                        "任务执行后触发 ls_dir 缓存增量刷新失败 task_id=%s task_uid=%s err=%s",
                        task_id,
                        str(getattr(task, "task_uid", "") or ""),
                        str(exc),
                    )
                    log.line(f"WARN: ls_dir 缓存增量刷新触发失败 err={str(exc).strip() or type(exc).__name__}")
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

            log.set_stage("end")
            log.section("程序结束")
            finished_at_local = datetime.now(timezone.utc).replace(tzinfo=None)
            duration_s = (finished_at_local - log.started_at).total_seconds()
            log.line(f"状态: {final_status}")
            log.line(f"运行时长: {duration_s:.2f}s")
            payload = ExecutionPayload(
                status=final_status,
                message=final_message,
                tree_summary=str(getattr(tree, "_combined_summary", None) or tree),
                stage=log.stage,
                run_log=log.render(),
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
        except Exception as exc:
            status = 'skipped' if isinstance(exc, SkipTask) else 'failed'
            stage = log.stage or "unknown"
            message = str(exc).strip() or type(exc).__name__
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
                and stage in SHARE_LINK_STAGES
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
                and persist_execution
                and task_id > 0
                and str(getattr(task, "task_type", "") or "") == "drama"
            ):
                log.section("自动修复")
                try:
                    from app.services.drama_share_repair import repair_banned_drama_tasks

                    repair_result = self._write_with_session(
                        lambda db: repair_banned_drama_tasks(db, task_ids={task_id})
                    )
                    repaired_items = list((repair_result or {}).get("items") or [])
                    if repaired_items:
                        item = repaired_items[0]
                        se = ""
                        if item.get("season") is not None and item.get("episode") is not None:
                            se = f" S{int(item['season']):02d}E{int(item['episode']):02d}"
                        log.line(
                            "OK: 已自动修复换链"
                            f"{se} new={str(item.get('new_shareurl') or '').strip()}"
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
                run_log=log.render(),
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

        execution = TaskExecution(
            task_id=task_id,
            status=payload.status,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc).replace(tzinfo=None),
            tree_summary=payload.tree_summary,
            message=payload.message,
            stage=payload.stage,
            run_log=payload.run_log,
            adapter_snapshot=json.dumps(payload.adapter_snapshot, ensure_ascii=False),
            plugins_snapshot=json.dumps(payload.plugins_snapshot, ensure_ascii=False),
        )
        if not persist_execution:
            execution.id = 0
            setattr(execution, "_has_new_files", bool(getattr(task, "_runtime_has_new_files", False)))
            if keep_runtime_tree:
                setattr(execution, "_runtime_tree", getattr(task, "_runtime_tree", None))
            setattr(execution, "_runtime_task_data", getattr(task, "_runtime_task_data", None))
            setattr(execution, "_runtime_adapter", getattr(task, "_runtime_adapter", None))
            self._attach_link_runtime_meta(execution, task)
            return execution
        runtime_tree = getattr(task, "_runtime_tree", None)
        transferred_entries = getattr(runtime_tree, "_transferred_history_entries", None) if runtime_tree is not None else None
        self._persist_execution_detached(
            execution,
            transferred_entries=transferred_entries if isinstance(transferred_entries, list) else None,
        )
        setattr(execution, "_snapshot_row_id", snapshot_row_id)
        setattr(execution, "_has_new_files", bool(getattr(task, "_runtime_has_new_files", False)))
        if keep_runtime_tree:
            setattr(execution, "_runtime_tree", getattr(task, "_runtime_tree", None))
        setattr(execution, "_runtime_task_data", getattr(task, "_runtime_task_data", None))
        setattr(execution, "_runtime_adapter", getattr(task, "_runtime_adapter", None))
        self._attach_link_runtime_meta(execution, task)
        return execution
