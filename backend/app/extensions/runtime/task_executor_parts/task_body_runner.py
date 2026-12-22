"""v2.66.0: TaskExecutor 主执行流、账号容灾重试、后置插件/快照/进度索引与异常收尾。"""

from __future__ import annotations

import json
import logging
import re
import traceback
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drama_executor import SkipTask
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.plugin_hooks import PluginHookRunner, plugin_key_from_definition
from app.extensions.runtime.plugin_loader import sync_plugin_definitions
from app.extensions.runtime.plugin_registry import PluginRegistry
from app.extensions.runtime.task_executor_parts.drama_links_runner import SHARE_LINK_STAGES
from app.extensions.runtime.task_executor_parts.cross_drive_runner import transfer_with_backups
from app.extensions.runtime.task_executor_parts.history_and_state import (
    ExecutionPayload,
    _plugin_meta_value,
    _truncate,
)
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services import audit, drama_autosource_ephemeral as ephemeral
from app.services.drama_share_autoupdate import is_115_auto_update_task, resolve_drama_shareurl_update

logger = logging.getLogger(__name__)


def _te_mod():
    from app.extensions.runtime import task_executor

    return task_executor


def _can_search_after_transfer(task_data: dict, task: Task) -> bool:
    if "selected_fids" in (task_data.get("extra") or {}):
        return False
    if task_data.get("task_type") != "drama" or task_data.get("_autoupdate_searched_in_prep"):
        return False
    if not str(getattr(task, "shareurl", "") or "").strip() or getattr(task, "shareurl_ban", None):
        return True
    extra = task_data.get("extra") or {}
    cfg = extra.get("auto_search")
    if not isinstance(cfg, dict):
        return True
    trigger = str(cfg.get("trigger") or "").strip().lower()
    if trigger == "on_missing":
        return False
    return bool(not cfg.get("keep_manual") or extra.get("dynamic_search_each_run")
                or trigger in {"when_outdated", "both"})


def _same_drive_backups(task: Task) -> list[dict]:
    from app.services.drama_link_stability import same_share
    from app.services.task_share_links import STATUS_INVALID, load_share_links

    if task.task_type != "drama":
        return []
    drive = AdapterRegistry.detect_drive_type(task.shareurl)
    return [link for link in load_share_links(task)
            if drive and link["status"] != STATUS_INVALID and not same_share(link["url"], task.shareurl)
            and AdapterRegistry.detect_drive_type(link["url"]) == drive]


def _promote_confirmed_backup(db: Session, task_id: int, banned_url: str, started_at: datetime, data=None, snapshot_id=None):
    """Only promote a file identified in this run, the destination and a complete preview."""
    from app.services.drama_landing_proof import backup_landed_names
    from app.services._parts_b7_fix2.binding import verified_preview
    from app.services.task_share_links import promote_link, remember_landing

    row = db.get(Task, task_id)
    from app.schemas.task_browse import SharePreviewBatchIn
    from app.services.drama_share_repair_gates import (
        capture_binding_snapshot, manual_search_locked, verify_binding_lock_before_switch, resolve_effective_target_season,
    )
    from app.services.share_preview_batch import preview_share_batch
    from app.services.drama_start_anchor import task_extra

    if not row or not row.shareurl_ban or row.shareurl != banned_url or manual_search_locked(row) or not snapshot_id:
        return None
    snapshot = capture_binding_snapshot(row)
    extra = task_extra(row)
    season = resolve_effective_target_season(row, extra.get("target_season", extra.get("season")))
    for link in _same_drive_backups(row):
        url = link["url"]
        names = backup_landed_names(db, row, data or {}, snapshot_id, url, started_at)
        if names:
            out, _ = preview_share_batch(db, SharePreviewBatchIn(shareurls=[url], account_name=row.account_name))
            if not any(item.shareurl == url and verified_preview(
                    item, row.taskname, media_type=row.tmdb_media_type or "tv", season=season,
                    tmdb_id=row.tmdb_id, landed=names) for item in out.items):
                continue
            if not verify_binding_lock_before_switch(db, row, snapshot, automatic=True)[0]:
                return None
            remember_landing(db, row, url)
            if promote_link(db, task_id, url, source="repair"):
                from app.services.drama_share_repair_gates import build_repair_stage_state, update_task_repair_stage

                state = build_repair_stage_state(candidate_found=True, resource_ready=True, binding_switched=True,
                                                 detail={"used_backup": True})
                state.update(cloud_saved=True, strm_generated=False, library_confirmed=False)
                update_task_repair_stage(row, state)
                db.flush()
                return row.shareurl, row.shareurl_list_json
    return None


class TaskBodyRunnerMixin:
    def _run_transfer_with_adapter_core(
        self,
        *,
        active_adapter: Any,
        task: Task,
        task_data: dict[str, Any],
        log: ExecutionLog,
        persist_execution: bool,
        quality_now_utc: datetime,
    ) -> tuple[str, Any]:
        from app.services.ingest_account_guard import verify_ingest_account

        active_acc_name = str(getattr(active_adapter, "account_name", "") or "").strip()
        active_drive_type = str(getattr(active_adapter, "DRIVE_TYPE", "") or "").strip().lower()
        if active_drive_type == "189":
            active_drive_type = "cloud189"

        def _resolve_runtime_account(db: Session) -> int:
            return verify_ingest_account(
                db, active_adapter, task_data.get("_runtime_account_name") or active_acc_name,
                task_data.get("_runtime_drive_type") or active_drive_type, task_data.get("_account_generation")
            )

        # 等待写锁期间账号可能已停用或改为播放/灾备角色，必须重读，不能借同盘其他行授权。
        active_acc_id = self._read_with_session(_resolve_runtime_account)
        if not getattr(active_adapter, "is_active", False):
            if not active_adapter.init() or not active_adapter.is_active:
                raise RuntimeError(f"账号「{active_acc_name}」登录失效，请重新登录。")
            active_acc_id = self._read_with_session(_resolve_runtime_account)
        task_data["task_id"] = int(getattr(task, "id", 0) or 0)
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
            from app.services.drama_start_anchor import binding_version
            task_data["_transfer_binding"] = (task.task_uid, task.shareurl, binding_version(task),
                                              getattr(task, "account_name", None), task_data["savepath"])
            from app.services.drama_writer_scope import transfer_sequence
            with transfer_sequence(task.id, active_adapter) as guarded:
                res_tree = self._execute_drama_all_links(
                    task=task, task_data=task_data, adapter=guarded, log=log, persist_execution=persist_execution,
                )
            if task_data.get("_linkless"):
                ephemeral.persist_history(self, task, res_tree, active_acc_id, task_data)
            else:
                self._persist_transferred_history(task=task, tree=res_tree, account_id=active_acc_id)

            if persist_execution:
                self._persist_quality_state(task=task, tree=res_tree, now_utc=quality_now_utc)
        else:
            log.set_stage("execute_generic")
            log.section("转存任务")
            res_tree = self._execute_with_adapter(active_adapter, task_data)
        return tt_norm, res_tree

    def _run_post_transfer_plugins_and_snapshot(
        self,
        *,
        task: Task,
        task_id: int,
        task_data: dict[str, Any],
        task_type_norm: str,
        tree: Any,
        adapter: Any,
        account_manager: Any,
        plugins: list[Any],
        is_drama_task: bool,
        should_defer_plugins: bool,
        should_run_drama_plugins: bool,
        defer_plugins: bool,
        keep_runtime_tree: bool,
        persist_execution: bool,
        selected_account_name: str,
        log: ExecutionLog,
    ) -> tuple[bool, int | None]:
        snapshot_row_id: int | None = None
        has_new_files = True
        default_adapter = account_manager.get_default_adapter() if account_manager is not None else None
        if task_type_norm in ("drama", "generic", ""):
            transfer_count = None
            if hasattr(tree, "_transfer_count"):
                try:
                    transfer_count = int(getattr(tree, "_transfer_count") or 0)
                except Exception as exc:
                    logger.debug("read tree._transfer_count fallback: %s", exc)
                    transfer_count = 0
            if transfer_count is None:
                try:
                    transfer_count = int(getattr(tree, "size", lambda: 0)() > 1)
                except Exception as exc:
                    logger.debug("read tree.size fallback: %s", exc)
                    transfer_count = 0
            has_new_files = bool(transfer_count)
        if keep_runtime_tree:
            setattr(task, "_runtime_tree", tree)
        setattr(task, "_runtime_task_data", task_data)
        setattr(task, "_runtime_adapter", adapter)
        setattr(task, "_runtime_has_new_files", has_new_files)

        task_data, plugins = self._run_post_transfer_unarchive_and_plugins(
            task_id=task_id,
            task_data=task_data,
            tree=tree,
            adapter=adapter,
            default_adapter=default_adapter,
            plugins=plugins,
            is_drama_task=is_drama_task,
            should_run_drama_plugins=should_run_drama_plugins,
            defer_plugins=defer_plugins,
            has_new_files=has_new_files,
            log=log,
        )
        if _can_search_after_transfer(task_data, task) and self._read_with_session(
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
                    from app.services.drama_share_expiry import redact_share_url_for_log

                    log.line(
                        "OK: 自动换链成功"
                        f"{se} old={redact_share_url_for_log(update_result.get('old_shareurl'))}"
                        f" new={redact_share_url_for_log(update_result.get('new_shareurl'))}"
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
            from app.services.task_savepath_snapshot import SavepathNotCreatedError, has_prior_non_empty_snapshot

            def _can_skip_lazy_uncreated_snapshot() -> bool:
                return not self._read_with_session(
                    lambda db: has_prior_non_empty_snapshot(
                        db,
                        task_uid=str(getattr(task, "task_uid", "") or ""),
                        savepath=task_data.get("savepath"),
                    )
                )

            savepath_deferred_uncreated = getattr(
                tree, "_dest_dir_deferred", task_data.get("_savepath_deferred_missing"),
            ) is True
            try:
                snapshot_row_id = self._capture_snapshot_outside_main_session(
                    task=task, task_data=task_data, adapter=adapter, log=log,
                )
                if has_new_files and snapshot_row_id is None:
                    raise RuntimeError("转存后未能生成保存目录快照")
            except Exception as exc:
                if (savepath_deferred_uncreated and not has_new_files
                        and isinstance(exc, SavepathNotCreatedError) and _can_skip_lazy_uncreated_snapshot()):
                    log.line("目标目录尚未按需创建且本次无新增文件，跳过进度快照")
                else:
                    from app.services.operation_logs import write_operation_log

                    log.line(f"保存路径快照刷新失败（{type(exc).__name__}）")
                    self._write_with_session(lambda db: write_operation_log(
                        db, module="drama", action="savepath_scan", status="failed", trigger="scheduler",
                        target_type="task", target_id=str(task_id), summary="转存目录扫描失败，保留历史快照"))
        scan_ok = False
        if has_new_files:
            try:
                scan_result = self._trigger_targeted_lsdir_refresh(
                    task=task,
                    task_data=task_data,
                    adapter=adapter,
                    tree=tree,
                    log=log,
                )
                scan_ok = scan_result is True or (isinstance(scan_result, dict) and scan_result.get("ok") is True)
            except Exception as exc:
                logger.warning(
                    "任务执行后触发 ls_dir 缓存增量刷新失败 task_id=%s task_uid=%s err=%s",
                    task_id,
                    str(getattr(task, "task_uid", "") or ""),
                    str(exc),
                )
                log.line(f"WARN: ls_dir 缓存增量刷新触发失败 err={str(exc).strip() or type(exc).__name__}")
        if persist_execution and task_id > 0 and is_drama_task and not task_data.get("_linkless"):
            try:
                from app.services.drama_landing_proof import verify_replacement
                if (snapshot_row_id and has_new_files and task.shareurl_ban
                        and "selected_fids" not in (task_data.get("extra") or {})):
                    backup = self._write_with_session(lambda db: _promote_confirmed_backup(
                        db, task_id, task.shareurl, log.started_at, task_data, snapshot_row_id))
                    if backup:
                        task.shareurl, task.shareurl_list_json = backup
                        task.shareurl_ban = task.startfid = task_data["startfid"] = None
                        task_data["shareurl"] = task.shareurl
                self._write_with_session(lambda db: verify_replacement(
                    db, task_id, task_data, snapshot_row_id, has_new_files=has_new_files, scan_ok=scan_ok,
                ))
            except Exception as exc:
                logger.debug("更新换链媒体库验证阶段跳过 task_id=%s err=%s", task_id, exc)
        return has_new_files, snapshot_row_id

    def _run_post_transfer_unarchive_and_plugins(
        self,
        *,
        task_id: int,
        task_data: dict[str, Any],
        tree: Any,
        adapter: Any,
        default_adapter: Any,
        plugins: list[Any],
        is_drama_task: bool,
        should_run_drama_plugins: bool,
        defer_plugins: bool,
        has_new_files: bool,
        log: ExecutionLog,
    ) -> tuple[dict[str, Any], list[Any]]:
        addition_cfg = task_data.get("addition") if isinstance(task_data.get("addition"), dict) else {}
        unarchive_cfg = addition_cfg.get("auto_unarchive") if isinstance(addition_cfg.get("auto_unarchive"), dict) else {}
        extra_cfg = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
        if has_new_files and (bool(unarchive_cfg.get("enable")) or bool(extra_cfg.get("auto_unzip"))):
            log.set_stage("auto_unarchive")
            log.section("自动云解压")
            try:
                from app.extensions.plugins.auto_unarchive import Auto_unarchive

                unarchiver = Auto_unarchive(global_enable=False, max_concurrent=3)
                task_data = unarchiver.run(task_data, account=adapter, tree=tree, emit_line=log.line) or task_data
            except Exception as unarchive_exc:
                logger.warning("任务自动云解压失败 task_id=%s err=%s", task_id, unarchive_exc)
                log.line(f"WARN: 自动云解压失败 err={str(unarchive_exc).strip() or type(unarchive_exc).__name__}")

        if defer_plugins:
            return task_data, plugins
        if is_drama_task and should_run_drama_plugins:
            if not has_new_files:
                log.set_stage("plugin_run")
                log.section("插件执行")
                log.line("跳过: 本次无新增文件")
                return task_data, plugins
            log.set_stage("load_plugins")
            plugins = self._write_with_session(lambda db: PluginRegistry(db).load_active_plugins())
        elif is_drama_task:
            return task_data, plugins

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
                    if is_drama_task:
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
        for item in plugins or []:
            definition = item.get("definition")
            instance = item.get("instance")
            key = plugin_key_from_definition(definition)
            if not bool(getattr(instance, "is_active", False)):
                if is_drama_task:
                    log.line(f"SKIP: {key}（is_active=false）")
                continue
            if not hasattr(instance, "task_after"):
                log.line(f"INFO: {key}（无 task_after）")
                continue
            log.line(f"RUN: {key}（task_after）")
        PluginHookRunner.task_after(plugins, [task_data], adapter or default_adapter, emit_line=log.line)
        return task_data, plugins



    def _run_transfer_with_account_failover(
        self,
        *,
        write_lease: ExitStack,
        task: Task,
        task_data: dict[str, Any],
        adapter: Any,
        selected_account_name: str,
        account_manager: Any,
        log: ExecutionLog,
        persist_execution: bool,
        quality_now_utc: datetime,
    ) -> tuple[str, Any, Any, str]:
        from app.services import account_selector
        from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

        original_path = str(task_data.get("savepath") or getattr(task, "savepath", "") or "/")
        original_meta = (task_data.get("extra") or {}).get("savepath_auto")

        def transfer(active_adapter: Any, name: str):
            drive_type = str(
                getattr(active_adapter, "DRIVE_TYPE", "") or task_data.get("drive_type") or ""
            ).strip().lower()
            if drive_type == "189":
                drive_type = "cloud189"
            generations = getattr(account_manager, "account_generations", None)
            if generations is not None:
                if name not in generations:
                    raise RuntimeError("转存账号不匹配，请重新选择账号。")
                task_data["_account_generation"] = generations[name]
            else:
                from app.models.drive_account import DriveAccount

                task_data["_account_generation"] = self._read_with_session(lambda db: db.execute(
                    select(DriveAccount.id, DriveAccount.credential_epoch).where(DriveAccount.name == name)
                ).first())
            self._prepare_runtime_destination(task, task_data, log, name, drive_type, original_path, original_meta)
            paths = [task_data["savepath"]]
            if drive_type == "uc":
                paths.append("/来自：分享")
            write_lease.enter_context(acquire_account_write(
                normalize_account_key(name or task_data.get("account_name") or getattr(task, "account_name", None)),
                paths=paths,
                owner=f"drama:{getattr(task, 'taskname', '') or getattr(task, 'id', '')}",
                wait_seconds=120.0,
            ))
            with account_selector.acquire_inflight(name):
                return self._run_transfer_with_adapter_core(
                    active_adapter=active_adapter,
                    task=task,
                    task_data=task_data,
                    log=log,
                    persist_execution=persist_execution,
                    quality_now_utc=quality_now_utc,
                )

        try:
            task_type_norm, tree = transfer(adapter, selected_account_name)
            account_selector.record_outcome(selected_account_name, ok=True)
            return task_type_norm, tree, adapter, selected_account_name
        except Exception as first_exc:
            # 切号前释放主账号，避免两个任务交叉切换时互等。
            write_lease.close()
            err_kind = account_selector.is_account_level_error(first_exc)
            if not err_kind or isinstance(first_exc, SkipTask) or "selected_fids" in (task_data.get("extra") or {}):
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
            log.line(f"FAILOVER: 账号 '{selected_account_name}' 出现账号级异常（{err_kind}），自动切换备用账号 '{backup_name}' 重试一次")
            adapter = backup_adapter
            selected_account_name = backup_name
            try:
                task_type_norm, tree = transfer(adapter, selected_account_name)
                account_selector.record_outcome(selected_account_name, ok=True)
                return task_type_norm, tree, adapter, selected_account_name
            except Exception as second_exc:
                err_kind2 = account_selector.is_account_level_error(second_exc)
                if err_kind2 and not isinstance(second_exc, SkipTask):
                    account_selector.record_outcome(selected_account_name, ok=False, error_kind=err_kind2)
                raise

    def _run_task_body(
        self,
        task: Task,
        *,
        write_lease: ExitStack,
        account_manager: Any = None,
        init_account_for_task: bool = True,
        log: ExecutionLog | None = None,
        persist_execution: bool = True,
        defer_plugins: bool = False,
        allow_drama_plugins: bool = False,
        keep_runtime_tree: bool = False,
        repair_banned_after: bool = False,
        force_bypass_quality_wait: bool = False, quality_now_utc: datetime | None = None, bypass_runweek: bool = False,
        audit_enabled: bool = True,
        audit_actor: object | None = None,
        audit_source: str = audit.SOURCE_AUTO,
        audit_ip: str | None = None,
    ) -> TaskExecution:
        log = log or ExecutionLog()
        log.set_stage("init")
        log.section("程序开始")
        started = log.started_at
        local_start = (started if started.tzinfo else started.replace(tzinfo=timezone.utc)).astimezone(timezone(timedelta(hours=8)))
        log.line(f"执行时间: {local_start.strftime('%Y-%m-%d %H:%M:%S')}")
        log.line(f"任务名称: {task.taskname}")
        from app.services.drama_candidate_log import safe_log
        log.line("全自动无主链追更" if ephemeral.is_linkless_autosource(task) else f"分享链接: {safe_log(task.shareurl)}")
        log.line(f"保存路径: {task.savepath}")
        log.line("")

        if not defer_plugins:
            try:
                self._write_with_session(sync_plugin_definitions)
            except Exception as exc:
                logger.warning("同步插件定义失败，将继续使用数据库已有插件配置: %s", exc)
        external_manager = account_manager is not None
        if account_manager is None:
            account_manager = self._read_with_session(lambda db: _te_mod().DatabaseAccountManager(db))
        quality_now_utc = quality_now_utc or datetime.now(timezone.utc)
        task_data, extra_cfg, preloaded_quality_policy, preloaded_tmdb_genres = self._prepare_task_data_and_rules(
            task=task,
            log=log,
            quality_now_utc=quality_now_utc,
        )
        _zero_backfilled, early_exec = self._prepare_task_tmdb_and_ownership(
            task=task,
            task_data=task_data,
            extra_cfg=extra_cfg,
            preloaded_quality_policy=preloaded_quality_policy,
            preloaded_tmdb_genres=preloaded_tmdb_genres,
            account_manager=account_manager,
            init_account_for_task=init_account_for_task,
            log=log,
            persist_execution=persist_execution,
            keep_runtime_tree=keep_runtime_tree,
            quality_now_utc=quality_now_utc, force_bypass_quality_wait=force_bypass_quality_wait, bypass_runweek=bypass_runweek,
            manual_trigger=(audit_source == audit.SOURCE_MANUAL),
        )
        if early_exec is not None:
            return early_exec

        adapter, plugins, is_drama_task, should_defer_plugins, should_run_drama_plugins, started_at, no_adapter_exec = (
            self._prepare_plugins_and_adapter(
                task=task,
                task_data=task_data,
                account_manager=account_manager,
                external_manager=external_manager,
                defer_plugins=defer_plugins,
                allow_drama_plugins=allow_drama_plugins,
                log=log,
                persist_execution=persist_execution,
            )
        )
        if no_adapter_exec is not None:
            return no_adapter_exec

        task_id = int(getattr(task, "id", 0) or 0)
        snapshot_row_id: int | None = None
        selected_account_name = str(getattr(adapter, "account_name", None) or getattr(adapter, "nickname", "") or "").strip()
        try:
            log.set_stage("validate_account")
            log.section("验证账户")
            transfer = ephemeral.transfer if task_data.get("_linkless") else transfer_with_backups
            task_type_norm, tree, adapter, selected_account_name = transfer(
                self, banned=bool(not task_data.get("_linkless") and task.shareurl_ban and not _same_drive_backups(task)),
                write_lease=write_lease,
                task=task,
                task_data=task_data,
                adapter=adapter,
                selected_account_name=selected_account_name,
                account_manager=account_manager,
                log=log,
                persist_execution=persist_execution,
                quality_now_utc=quality_now_utc,
            )
            has_new_files, snapshot_row_id = self._run_post_transfer_plugins_and_snapshot(
                task=task,
                task_id=task_id,
                task_data=task_data,
                task_type_norm=task_type_norm,
                tree=tree,
                adapter=adapter,
                account_manager=account_manager,
                plugins=plugins,
                is_drama_task=is_drama_task,
                should_defer_plugins=should_defer_plugins,
                should_run_drama_plugins=should_run_drama_plugins,
                defer_plugins=defer_plugins,
                keep_runtime_tree=keep_runtime_tree,
                persist_execution=persist_execution,
                selected_account_name=selected_account_name,
                log=log,
            )
            payload = self._build_success_summary_and_status(
                task=task,
                task_id=task_id,
                tree=tree,
                adapter=adapter,
                plugins=plugins,
                has_new_files=has_new_files,
                log=log,
            )
        except Exception as exc:
            payload = self._handle_task_body_exception(
                exc=exc,
                task=task,
                task_id=task_id,
                task_data=task_data,
                adapter=adapter,
                plugins=plugins,
                persist_execution=persist_execution,
                log=log,
                repair_banned_after=repair_banned_after and not task_data.get("_cross_drive_attempted"),
                audit_enabled=audit_enabled,
                audit_actor=audit_actor,
                audit_source=audit_source,
                audit_ip=audit_ip,
            )
        execution = TaskExecution(
            task_id=task_id,
            status=payload.status,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc).replace(tzinfo=None),
            tree_summary=payload.tree_summary,
            message=safe_log(payload.message),
            stage=payload.stage,
            run_log=safe_log(payload.run_log),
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
