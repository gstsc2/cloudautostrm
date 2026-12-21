"""v2.66.0: TaskExecutor 执行前准备（规则/历史/画质/库去重/TMDB/IngestOwnership/插件与适配器）。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from app.services import drama_autosource_ephemeral as ephemeral
from app.services.drama_run_policy import drama_runner, pending_trial

from sqlalchemy import select

from app.extensions.runtime.drama_executor import evaluate_drama_schedule_skip_reason
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.plugin_hooks import PluginHookRunner, plugin_key_from_definition
from app.extensions.runtime.plugin_loader import sync_plugin_definitions
from app.extensions.runtime.plugin_registry import PluginRegistry
from app.extensions.runtime.task_executor_parts.history_and_state import (
    _normalize_transferred_history,
    _plugin_meta_value,
)
from app.extensions.runtime.drama_orchestrator.multi_version import drama_destination_options
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services.drama_cross_progress import active_account
from app.services.system_settings import get_save_rule_runtime_config

logger = logging.getLogger(__name__)


def _library_accounts(task, extra, data):
    if active_account(task):
        return [data.get("account_name")]
    names = extra.get("preferred_accounts")
    return [name.strip() for name in names if isinstance(name, str) and name.strip()] if isinstance(names, list) else []


def _te_mod():
    from app.extensions.runtime import task_executor

    return task_executor


class TaskBodyPrepMixin:
    def _check_initial_catchup_pending(self, task: Task, task_data: dict[str, Any]) -> bool:
        task_id_val = int(getattr(task, "id", 0) or 0)
        if task_id_val <= 0:
            return False
        has_prior_success = self._read_with_session(
            lambda db: db.scalar(
                select(TaskExecution.id)
                .where(TaskExecution.task_id == task_id_val, TaskExecution.status == "success")
                .limit(1)
            )
            is not None
        )
        return not bool(has_prior_success)

    def _prepare_auto_runweek(self, task: Task, task_data: dict, now: datetime) -> None:
        from app.services.drama_share_queue_policy import auto_runweek_bypass, last_finished_start

        task_data["initial_catchup_pending"] = self._check_initial_catchup_pending(task, task_data)
        cfg = task_data["extra"].get("auto_search")
        if isinstance(cfg, dict) and cfg.get("last_switch_diff"):
            task_data["last_non_skipped_at"] = self._read_with_session(lambda db: last_finished_start(db, task.id))
        task_data["auto_runweek_reason"] = auto_runweek_bypass(task_data, now)

    def _prepare_task_data_and_rules(
        self,
        *,
        task: Task,
        log: ExecutionLog,
        quality_now_utc: datetime,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, Any]:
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
        if ephemeral.is_linkless_autosource(task, task_data.get("extra")):
            task_data["_source_refs"] = ephemeral.prior_refs(task_data.get("transferred_history"))
            task_data.update(shareurl="", shareurls=[], startfid=None, _linkless=True)
        task_data["transferred_history"] = _normalize_transferred_history(task_data.get("transferred_history"))

        # 同步监控整理的全局综艺集号与加更/衍生版策略（支持单任务 extra 覆写）及单任务自定义命名模板方案（v2.60.1）
        extra_cfg = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
        custom_tpl_id = str(extra_cfg.get("custom_naming_template_id") or "").strip()
        try:
            from app.services import system_settings as _sys_settings
            from app.services.drama_episode_slot import read_allow_hdr_variants_coexist
            from app.services.monitor_organize.identify_words import get_global_identify_words

            global_v_mode, global_v_extra_pol, global_v_extra_kws, global_id_rules, custom_tpl, allow_hdr_coexist = self._read_with_session(
                lambda db: (
                    _sys_settings.get_variety_episode_mode(db),
                    *_sys_settings.get_variety_extra_config(db),
                    get_global_identify_words(db),
                    _sys_settings.resolve_custom_naming_template(db, custom_tpl_id) if custom_tpl_id else None,
                    read_allow_hdr_variants_coexist(db),
                )
            )
            task_data["allow_hdr_variants_coexist"] = bool(allow_hdr_coexist)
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

        # v2.61.3 (WP-2.4 #1): 合并短会话预加载本地 TMDBMediaCache（tmdb_series_title + genres）与全局画质策略，
        # 确保在 collect_library_existing_episodes（判重）与洗版之前即已具备标准剧名，彻底修复带后缀任务名判重/洗版失效
        preloaded_quality_policy: dict[str, Any] | None = None
        preloaded_tmdb_genres: Any = None
        try:
            from app.models.tmdb_media_cache import TMDBMediaCache
            from app.services.system_settings import get_drama_quality_policy

            def _preload_tmdb_and_quality(rdb: Session) -> tuple[dict[str, Any], Any, str | None]:
                g_pol = get_drama_quality_policy(rdb)
                genres_val = None
                series_title: str | None = None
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
                                if mt_q == "tv" and task_data["auto_season_subdir"]:
                                    task_data["tmdb_tv_seasons"] = parsed_tp.get("seasons") or parsed_tp.get("seasons_full")
                                raw_t = parsed_tp.get("name") if mt_q == "tv" else parsed_tp.get("title")
                                if raw_t and str(raw_t).strip():
                                    series_title = str(raw_t).strip()
                        except (TypeError, ValueError) as tp_exc:
                            logger.debug("task_executor preload tmdb cache parse skipped: %s", tp_exc)
                return g_pol, genres_val, series_title

            preloaded_quality_policy, preloaded_tmdb_genres, preloaded_title = self._read_with_session(
                _preload_tmdb_and_quality
            )
            if preloaded_title:
                task_data["tmdb_series_title"] = preloaded_title
        except Exception as preload_exc:
            logger.debug("task_executor preload tmdb/quality inputs skipped: %s", preload_exc)

        # F-078 + v2.40.0: 收集目标媒体库（含任务多账号优先级全部账号）已入库的集/期签名，避免换盘/重命名后重复转存
        if not task_data["allow_multi_version_coexist"] and extra_cfg.get("dedup_library_episodes", True) is not False:
            try:
                from app.services.library_episode_dedup import collect_library_existing_episodes

                pref_accs = _library_accounts(task, extra_cfg, task_data)
                task_data["library_existing_episodes"] = self._read_with_session(
                    lambda db: collect_library_existing_episodes(
                        db,
                        account_name=task_data.get("account_name"),
                        account_names=pref_accs or None,
                        taskname=str(task_data.get("taskname") or ""),
                        tmdb_series_title=task_data.get("tmdb_series_title"),
                        tmdb_id=task_data.get("tmdb_id"),
                        media_type=task_data.get("tmdb_media_type"),
                        task_uid=task_data.get("task_uid"),
                        savepath=task_data.get("savepath"),
                    )
                )
            except Exception as exc:
                logger.debug("task_executor collect library_existing_episodes failed: %s", exc)
                task_data["library_existing_episodes"] = set()
        else:
            task_data["library_existing_episodes"] = set()

        if active_account(task):
            from app.services.drama_cross_progress import covered_pairs

            allow = task_data["allow_multi_version_coexist"] or extra_cfg.get("manual_full_upgrade")
            task_data["_cross_drive_pairs"] = self._read_with_session(
                lambda db: covered_pairs(db, task, allow_current_upgrade=allow)
            )
            task_data["transferred_history"] = []
        return task_data, extra_cfg, preloaded_quality_policy, preloaded_tmdb_genres

    def _prepare_task_tmdb_and_ownership(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        extra_cfg: dict[str, Any],
        preloaded_quality_policy: dict[str, Any] | None,
        preloaded_tmdb_genres: Any,
        account_manager: Any,
        init_account_for_task: bool,
        log: ExecutionLog,
        persist_execution: bool,
        keep_runtime_tree: bool,
        quality_now_utc: datetime, force_bypass_quality_wait: bool = False, bypass_runweek: bool = False,
        manual_trigger: bool = False,
    ) -> tuple[bool, TaskExecution | None]:
        task_data["library_existing_episodes_detailed"] = {}
        try:
            from app.services.drama_quality_policy import normalize_quality_state, resolve_effective_quality_policy
            from app.services.system_settings import get_drama_quality_policy

            g_quality_policy = (preloaded_quality_policy if preloaded_quality_policy is not None
                                else self._read_with_session(get_drama_quality_policy))
            eff_quality_policy = resolve_effective_quality_policy(
                g_quality_policy, task_or_data=task_data, tmdb_genres=preloaded_tmdb_genres,
            )
            task_data["task_id"] = int(getattr(task, "id", 0) or 0)
            task_data["effective_quality_policy"] = eff_quality_policy
            task_data["quality_state"] = normalize_quality_state(extra_cfg.get("quality_state"))
            task_data["force_bypass_quality_wait"], task_data["bypass_runweek"] = bool(force_bypass_quality_wait), bool(bypass_runweek)
            task_data["manual_full_upgrade"] = bool(extra_cfg.get("manual_full_upgrade"))
            if quality_now_utc is not None:
                task_data["quality_now_utc"] = quality_now_utc

            # v2.59.0 Stage 2: 洗版模式下装载带画质与体积元数据的库内集数索引（零额外外网调用）
            if (
                extra_cfg.get("dedup_library_episodes", True) is not False
                and not task_data.get("allow_multi_version_coexist") and eff_quality_policy.enabled
                and eff_quality_policy.mode in ("upgrade", "wait_then_upgrade")
            ):
                try:
                    from app.services.library_episode_dedup import collect_library_existing_episodes_detailed

                    pref_accs_q = _library_accounts(task, extra_cfg, task_data)
                    task_data["library_existing_episodes_detailed"] = self._read_with_session(
                        lambda db: collect_library_existing_episodes_detailed(
                            db, account_name=task_data.get("account_name"), account_names=pref_accs_q or None,
                            taskname=str(task_data.get("taskname") or ""), tmdb_series_title=task_data.get("tmdb_series_title"),
                            tmdb_id=task_data.get("tmdb_id"), media_type=task_data.get("tmdb_media_type"), task_uid=task_data.get("task_uid"), savepath=task_data.get("savepath"),
                        )
                    )
                except Exception as det_exc:
                    logger.debug("task_executor collect library_existing_episodes_detailed failed: %s", det_exc)
        except Exception as qp_exc:
            logger.debug("task_executor load drama_quality_policy failed: %s", qp_exc)
            task_data["effective_quality_policy"] = None
            task_data["quality_state"] = {}
            task_data["force_bypass_quality_wait"], task_data["bypass_runweek"] = bool(force_bypass_quality_wait), bool(bypass_runweek)
            task_data["manual_full_upgrade"] = False

        if str(getattr(task, "task_type", "") or "") == "drama":
            extra = task_data.get("extra") or {}
            runweek_mode = str(extra.get("runweek_mode") or "manual").strip().lower()
            tmdb_id = int(task_data.get("tmdb_id") or 0)
            tmdb_media_type = str(task_data.get("tmdb_media_type") or "").strip().lower()
            task_data["tmdb_configured"] = False
            task_data["tmdb_update_weekdays"] = []
            task_data["tmdb_episode_weekdays"] = []
            if runweek_mode == "auto" or not task_data.get("runweek"):
                self._prepare_auto_runweek(task, task_data, quality_now_utc)
            if runweek_mode == "auto" and tmdb_id > 0 and tmdb_media_type == "tv":
                try:
                    from app.services.tmdb_cache import get_tmdb_detail_cached

                    configured, _detail, update_weekdays, episode_weekdays, _row = self._read_with_session(
                        lambda db: get_tmdb_detail_cached(db, media_type="tv", tmdb_id=tmdb_id)
                    )
                    task_data["tmdb_configured"] = bool(configured)
                    task_data["tmdb_update_weekdays"] = update_weekdays or []
                    task_data["tmdb_episode_weekdays"] = episode_weekdays or []
                    if isinstance(_detail, dict):
                        task_data["_schedule_detail"] = _detail
                        task_data["tmdb_next_air_date"] = getattr(_row, "next_episode_air_date", None)
                except Exception as exc:
                    logger.debug("task_executor tmdb weekday precheck failed: %s", exc)
                    task_data["tmdb_configured"] = False
                    task_data["tmdb_update_weekdays"] = []
                    task_data["tmdb_episode_weekdays"] = []

            # 前置调度检查：不满足调度条件时直接跳过，不再初始化账号/插件/适配器
            log.set_stage("validate_schedule")
            log.section("验证调度条件")
            schedule_skip_reason = _te_mod().evaluate_drama_schedule_skip_reason(task_data, line=log.line)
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
                    return False, execution
                self._persist_execution_detached(execution)
                return False, execution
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
                        fresh_title = detail.get("name") if tmdb_media_type == "tv" else detail.get("title")
                        if fresh_title and str(fresh_title).strip():
                            task_data["tmdb_series_title"] = str(fresh_title).strip()
                        if tmdb_media_type == "tv":
                            raw_seasons = detail.get("seasons") or task_data.get("tmdb_tv_seasons")
                            task_data["tmdb_tv_seasons"] = raw_seasons if isinstance(raw_seasons, list) else None
                            raw_seasons_full = detail.get("seasons_full")
                            task_data["tmdb_tv_seasons_full"] = raw_seasons_full if isinstance(raw_seasons_full, list) else None
                        if tmdb_media_type == "movie":
                            rd = str(detail.get("release_date") or "").strip()
                            if len(rd) >= 4 and rd[:4].isdigit():
                                task_data["tmdb_year"] = int(rd[:4])
                    else:
                        task_data.setdefault("tmdb_series_title", None)
                except Exception:
                    task_data.setdefault("tmdb_series_title", None)
            else:
                task_data.setdefault("tmdb_series_title", None)
        if drama_runner(extra_cfg).selected or (pending_trial(extra_cfg) and not ephemeral.is_linkless_autosource(task, extra_cfg)):
            task_data["shareurls"] = [task.shareurl]
            task_data["_autoupdate_searched_in_prep"] = True
            if init_account_for_task:
                account_manager.init_for_tasks([task_data])
            return False, None
        dyn_refreshed, dyn_early = self._prepare_dynamic_search_gate(
            task=task, task_data=task_data, extra_cfg=extra_cfg,
            preloaded_quality_policy=preloaded_quality_policy, log=log,
            persist_execution=persist_execution, quality_now_utc=quality_now_utc,
            manual=bool(manual_trigger),
        )
        if dyn_early is not None:
            return bool(dyn_refreshed), dyn_early

        zero_link_backfilled, early_execution = self._prepare_zero_link_drama_backfill(
            task=task, task_data=task_data, log=log, persist_execution=persist_execution,
        )
        if zero_link_backfilled:
            task_data["_autoupdate_searched_in_prep"] = True
        if early_execution is not None:
            return bool(zero_link_backfilled), early_execution

        if init_account_for_task or zero_link_backfilled or dyn_refreshed:
            account_manager.init_for_tasks([task_data])
        return bool(zero_link_backfilled or dyn_refreshed), None

    def _prepare_dynamic_search_gate(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        extra_cfg: dict[str, Any],
        preloaded_quality_policy: dict[str, Any] | None,
        log: ExecutionLog,
        persist_execution: bool,
        quality_now_utc: datetime,
        manual: bool = False,
    ) -> tuple[bool, TaskExecution | None]:
        """v3.3.1 WP-D (INV-53): dynamic_search_each_run 前置门控（0 请求早退 / 动态搜源后同步账号与所有权）。"""
        is_drama_task = str(task_data.get("task_type") or "drama").strip().lower() in ("drama", "generic", "")
        task_id = int(getattr(task, "id", 0) or 0)
        linkless = ephemeral.is_linkless_autosource(task, extra_cfg)
        if drama_runner(extra_cfg).selected or (pending_trial(extra_cfg) and not linkless) or "selected_fids" in (task_data.get("extra") or {}):
            return False, None
        if not is_drama_task or task_id <= 0 or not (linkless or extra_cfg.get("dynamic_search_each_run")):
            return False, None

        from app.services import drama_share_autoupdate
        from app.services.system_settings import get_drama_quality_policy

        now_utc = quality_now_utc if quality_now_utc.tzinfo is not None else quality_now_utc.replace(tzinfo=timezone.utc)

        def _make_skipped(reason_msg: str) -> TaskExecution:
            log.set_stage("dynamic_search_gate")
            log.section("动态按缺集搜源门控")
            log.line(reason_msg)
            log.set_stage("end")
            finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            ex = TaskExecution(
                task_id=task_id,
                status="skipped",
                started_at=log.started_at,
                finished_at=finished_at,
                message=f"动态搜源检查：{reason_msg}",
                stage="dynamic_search_gate",
                run_log=log.render(),
                adapter_snapshot=json.dumps({}, ensure_ascii=False),
                plugins_snapshot=json.dumps([], ensure_ascii=False),
            )
            if not persist_execution:
                ex.id = 0
            else:
                self._persist_execution_detached(ex)
            return ex

        if linkless:
            log.set_stage("dynamic_search_gate")
            if pending_trial(extra_cfg):
                return False, _make_skipped("上次转存尚待核对")
            reason = ephemeral.prepare(self, task, task_data, now_utc, manual=manual)
            if reason:
                return False, _make_skipped(ephemeral.skip_message(reason))
            return True, None

        def _check_gate(db: Session) -> tuple[bool, str, bool, bool]:
            db_task = db.get(Task, task_id)
            if db_task is None:
                return False, "task_not_found", False, False
            g_pol = preloaded_quality_policy if preloaded_quality_policy is not None else get_drama_quality_policy(db)
            needs_q, _q_reason, _hint = drama_share_autoupdate._task_needs_quality_recheck(
                db, db_task, global_policy=g_pol, now_utc=now_utc,
            )
            should_skip, caught_reason, is_soft_probe = drama_share_autoupdate._evaluate_when_outdated_gate(
                db, db_task, now_utc=now_utc,
            )
            return should_skip, caught_reason, is_soft_probe, needs_q

        should_skip, caught_reason, is_soft_probe, needs_q = self._read_with_session(_check_gate)
        if should_skip and not needs_q and not task_data.get("auto_runweek_reason"):
            return False, _make_skipped(f"已追平进度且画质达标（{caught_reason}），0 次外网请求快速跳过")

        log.set_stage("dynamic_search_gate")
        log.section("动态按缺集搜源")

        def _run_search_tx(db: Session) -> dict[str, Any]:
            db_task = db.get(Task, task_id)
            if db_task is None:
                return {"updated": False, "reason": "task_not_found"}
            res = _te_mod().resolve_drama_shareurl_update(
                db, db_task, respect_toggle=False, trigger="dynamic_search_run", quality_recheck=needs_q,
            )
            if is_soft_probe:
                drama_share_autoupdate._record_caught_up_probe_timestamp(db_task, now_utc=now_utc)
            return {
                **(res or {}),
                "db_shareurl": str(getattr(db_task, "shareurl", "") or "").strip(),
                "db_shareurl_list_json": db_task.shareurl_list_json,
                "db_shareurl_ban": db_task.shareurl_ban,
                "db_account_name": getattr(db_task, "account_name", None),
                "db_savepath": str(getattr(db_task, "savepath", "") or "").strip(),
                "db_extra_json": getattr(db_task, "extra_json", None),
            }

        res = self._write_with_session(_run_search_tx) or {}
        task_data["_autoupdate_searched_in_prep"] = True
        if res.get("magnet_fallback_submitted"):
            mf = res.get("magnet_fallback") or {}
            return False, _make_skipped(f"已提交 115 磁力离线兜底（{mf.get('savepath') or '/云下载'}），等待离线完成后自动整理入库")

        new_url = str(res.get("new_shareurl") or res.get("db_shareurl") or "").strip()
        if new_url:
            from app.services.task_share_links import load_share_links

            changed_url = new_url != str(task_data.get("shareurl") or task.shareurl or "").strip()
            task_data["shareurl"] = task.shareurl = new_url
            if "db_shareurl_list_json" in res:
                task.shareurl_list_json = res["db_shareurl_list_json"]
                task.shareurl_ban = res["db_shareurl_ban"]
                task_data["shareurls"] = [item["url"] for item in load_share_links(task)]
            if res.get("updated"):
                task_data["startfid"] = task.startfid = None
            if res.get("db_account_name"):
                task_data["account_name"] = res["db_account_name"]
                task.account_name = res["db_account_name"]
            if res.get("db_savepath"):
                task_data["savepath"] = res["db_savepath"]
                task.savepath = res["db_savepath"]
            if isinstance(res.get("db_extra_json"), str) and res["db_extra_json"].strip():
                task.extra_json = res["db_extra_json"]
                try:
                    parsed = json.loads(res["db_extra_json"])
                    if isinstance(parsed, dict):
                        task_data["extra"] = {**(task_data.get("extra") or {}), **parsed}
                        task_data.update(drama_destination_options(task_data["extra"]))
                except ValueError:
                    logger.debug("dynamic_search_gate parse extra_json skipped")
            if changed_url:
                log.line("OK: 动态搜源就绪，已绑定新的分享链接")
            return True, None

        return False, _make_skipped(f"动态搜源暂未命中可用链接（{res.get('reason') or 'no_candidates'}）")

    def _prepare_runtime_destination(self, task, task_data, log, name, drive, original_path, original_meta):
        from app.services.savepath_reanchor import compute_reanchored_savepath, find_account_managed_root

        task_data.update(account_name=name, savepath=original_path, drive_type=drive,
                         _runtime_account_name=name, _runtime_drive_type=drive)
        task_data.pop("_runtime_account_id", None)
        task_data.pop("_direct_library_verified", None)
        task_data.pop("_savepath_fallback_reason", None)
        if isinstance(original_meta, dict) and not original_meta.get("user_customized"):
            mode = original_meta.get("mode") or "transfer"
            root, _ = self._read_with_session(lambda db: find_account_managed_root(
                db, account_name=name, drive_type=drive, mode=mode, strict_account=True,
            ))
            path, meta, _ = compute_reanchored_savepath(
                current_savepath=original_path, savepath_auto=original_meta, target_drive_type=drive, target_root=root,
            )
            task_data["savepath"] = path
            task_data["extra"] = {**task_data["extra"], "savepath_auto": meta}
        self._apply_direct_library_savepath_gate(task=task, task_data=task_data, log=log)
        self._apply_ingest_ownership_to_task_data(task_data)

    def _apply_direct_library_savepath_gate(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        log: ExecutionLog,
    ) -> None:
        """Phase 5-2: 直达媒体库执行前二次把关（不满足 TMDB/分类/目录校验时安全回退转存目录，不改用户偏好）。"""
        try:
            from app.services.drama_savepath_policy import evaluate_direct_library_execution_gate

            gate = self._read_with_session(
                lambda db: evaluate_direct_library_execution_gate(db, task=task, task_data=task_data)
            )
            if gate.get("fell_back") and gate.get("savepath"):
                log.line(f"提示：{gate.get('reason') or '未满足直达媒体库条件，已安全回退转存目录'} -> {gate['savepath']}")
            elif gate.get("checked") and gate.get("allowed_direct"):
                task_data["_direct_library_verified"] = True
        except Exception as gate_exc:
            logger.debug("task_executor direct_library_savepath_gate skipped: %s", gate_exc)

    def _apply_ingest_ownership_to_task_data(self, task_data: dict[str, Any]) -> None:
        """v2.66.0: IngestOwnership 裁定——追剧目录落入活跃监控源时将重命名/刷库/通知权移交监控整理。"""
        task_data["_ingest_owner_account"] = task_data.get("account_name")
        for key in ("_ingest_owner", "_ingest_handoff_rename", "_ingest_handoff_media_refresh", "_ingest_handoff_notify"):
            task_data.pop(key, None)
        try:
            from app.services.ingest_ownership import resolve_ingest_ownership

            ownership = self._read_with_session(
                lambda db: resolve_ingest_ownership(
                    db,
                    account_name=str(task_data.get("account_name") or ""),
                    savepath=str(task_data.get("savepath") or ""),
                )
            )
            task_data["_ingest_owner"] = ownership.owner
            task_data["_ingest_handoff_rename"] = bool(ownership.handoff_rename)
            task_data["_ingest_handoff_media_refresh"] = bool(ownership.handoff_media_refresh)
            task_data["_ingest_handoff_notify"] = bool(ownership.handoff_notify)
        except Exception as own_exc:
            logger.debug("task_executor resolve_ingest_ownership skipped: %s", own_exc)

    def _account_failure_message(self, data, last_error):
        from app.core.net_safety import scrub_sensitive_text
        from app.extensions.runtime.adapter_registry import AdapterRegistry
        from app.models.drive_account import DriveAccount
        from app.services.account_selector import drive_mismatch_message, is_in_cooldown
        from app.services.drive_account_roles import get_account_role, is_non_ingest_role
        from sqlalchemy import select

        name = str(data.get("account_name") or "").strip()
        drive = AdapterRegistry.detect_drive_type(data.get("shareurl") or "")

        def inspect_accounts(db):
            selected = db.scalar(select(DriveAccount.drive_type).where(DriveAccount.name == name)) if name else None
            target = drive or selected or data.get("drive_type")
            rows = db.scalars(select(DriveAccount).where(DriveAccount.drive_type == target, DriveAccount.enabled.is_(True)))
            return selected, [row.name for row in rows if not is_non_ingest_role(get_account_role(row))]

        selected, accounts = self._read_with_session(inspect_accounts)
        if message := drive_mismatch_message(name, selected, drive):
            return message
        target = drive or selected or data.get("drive_type")
        label = AdapterRegistry.get_drive_type_meta(target).get("drive_name") if target else "该网盘"
        if not accounts:
            return f"{label}暂无启用的入库账号，请先添加或启用匹配的账号。"
        if all(is_in_cooldown(n) for n in accounts):
            return f"{label}的入库账号正在冷却，请稍后重试。"
        if data.get("_cold_login_limited"):
            return f"{label}连续登录失败，已暂停尝试其他账号。请稍后重试或手动指定其他账号。"
        if not last_error:
            return f"{label}暂无健康的入库账号，请检查账号状态或稍后重试。"
        detail = f"（{scrub_sensitive_text(str(last_error))}）"
        return f"{label}账号登录已失效或登录失败，请检查网络并重新登录。{detail}"

    def _prepare_plugins_and_adapter(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        account_manager: Any,
        external_manager: bool,
        defer_plugins: bool,
        allow_drama_plugins: bool,
        log: ExecutionLog,
        persist_execution: bool,
    ) -> tuple[Any, list[Any], bool, bool, bool, datetime, TaskExecution | None]:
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
        if adapter is None and external_manager and not getattr(account_manager, "account_generations", None):
            try:
                fallback_manager = self._read_with_session(lambda db: _te_mod().DatabaseAccountManager(db))
                fallback_manager.init_for_tasks([task_data])
                account_manager = fallback_manager
                adapter = account_manager.get_adapter_for_task(task_data)
            except Exception:
                adapter = None
        if "selected_fids" in (task_data.get("extra") or {}) and task.account_name:
            if getattr(adapter, "account_name", None) != task.account_name:
                adapter = None
        started_at = datetime.now(timezone.utc).replace(tzinfo=None)
        task_id = int(getattr(task, "id", 0) or 0)
        snapshot_row_id: int | None = None

        from .cross_drive_runner import can_try

        if adapter is None and not task_data.get("_linkless") and not can_try(task, task_data, persist_execution):
            init_err_fn = getattr(account_manager, "get_last_init_error", None)
            last_err = init_err_fn(task_data) if callable(init_err_fn) else None
            fail_msg = self._account_failure_message(task_data, last_err)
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
                return None, plugins, is_drama_task, should_defer_plugins, should_run_drama_plugins, started_at, execution
            self._persist_execution_detached(execution)
            return None, plugins, is_drama_task, should_defer_plugins, should_run_drama_plugins, started_at, execution

        return adapter, plugins, is_drama_task, should_defer_plugins, should_run_drama_plugins, started_at, None
