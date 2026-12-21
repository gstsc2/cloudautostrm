"""F-087: 订阅/追剧任务只读「转存预演」（plan-transfer）。

在不创建远端目录、不触发 save_file 真实转存的前提下：
1. 读取分享链接文件列表（兼容分享根单层目录递归展开，与 R2-19 保持一致）；
2. 结合 F-078 目标媒体库按集/期判重（含 R2-106 `（上）（下）` 分片识别）+ 目标目录现存文件名判重 + 任务正则过滤；
3. 输出将转存文件数、预计总体积、已入库跳过数与逐项明细，帮助用户在开启订阅任务前规避百 GB 重复转存。
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drama_orchestrator.multi_version import drama_destination_options
from app.extensions.runtime.magic_rename import MagicRename
from app.models.drive_account import DriveAccount
from app.services import drama_autosource_ephemeral as ephemeral
from app.services.library_episode_dedup import (
    collect_library_existing_episodes,
    collect_library_existing_episodes_detailed,
    should_skip_by_episode_dedup,
)
from app.services.monitor_organize import episode_groups
from app.services.task_share_links import sanitize_shareurl
from app.services.task_transfer_plan_inputs import TransferPlanInputsMixin, _collect_share_files_readonly
from app.services.task_transfer_plan_results import (
    TransferPlanResultsMixin,
    _build_zero_link_preview_payload,
    _preview_zero_link_drama_transfer,
)

logger = logging.getLogger(__name__)


def _snapshot_task_obj(task: Any) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        id=int(getattr(task, "id", 0) or 0),
        task_uid=str(getattr(task, "task_uid", "") or ""),
        task_type=str(getattr(task, "task_type", "") or ""),
        taskname=str(getattr(task, "taskname", "") or ""),
        shareurl=str(getattr(task, "shareurl", "") or ""),
        savepath=str(getattr(task, "savepath", "") or ""),
        update_subdir=str(getattr(task, "update_subdir", "") or ""),
        tmdb_tv_seasons=getattr(task, "tmdb_tv_seasons", None),
        account_name=str(getattr(task, "account_name", "") or ""),
        tmdb_id=getattr(task, "tmdb_id", None),
        tmdb_media_type=getattr(task, "tmdb_media_type", None),
        **episode_groups.task_order_snapshot(task),
        extra_json=getattr(task, "extra_json", None),
        addition_json=getattr(task, "addition_json", None),
        pattern=str(getattr(task, "pattern", "") or ""),
        replace=str(getattr(task, "replace", "") or ""),
        ignore_extension=bool(getattr(task, "ignore_extension", False)),
    )


def _preview_rename_config(db: Session, extra: dict[str, Any]) -> dict[str, Any]:
    from app.models.tmdb_setting import TMDBSetting
    from app.services import system_settings, tmdb_settings

    row = db.get(TMDBSetting, tmdb_settings.DEFAULT_TMDB_SETTING_ID)
    cfg = tmdb_settings.load_tmdb_config(row) if row else {}
    custom_id = str(extra.get("custom_naming_template_id") or "").strip()
    custom = system_settings.resolve_custom_naming_template(db, custom_id) if custom_id else None
    policy, keywords = system_settings.get_variety_extra_config(db)
    return {
        "disabled": cfg.get("disable_guessit_tmdb_fallback_rename"),
        "tv_rename_template": (custom or {}).get("tv_template") or cfg.get("guessit_tmdb_tv_rename_template"),
        "movie_rename_template": (custom or {}).get("movie_template") or cfg.get("guessit_tmdb_movie_rename_template"),
        "variety_extra_policy": extra.get("variety_extra_policy") or policy,
        "variety_extra_keywords": extra.get("variety_extra_keywords") or keywords,
    }


def _preload_link_plan_db_context(
    db: Session,
    task: Any,
    *,
    shareurl: str,
    drive_type: str,
    extra: dict[str, Any],
    dedup_enabled: bool,
    adapter_override: Any = None,
) -> dict[str, Any]:
    """Phase 1 纯 DB 读取：一次性装配账号管理器、TMDB 缓存、库内已存集、画质策略与魔法正则，供无 DB 外网阶段复用。"""
    from app.models.tmdb_media_cache import TMDBMediaCache
    from app.services import system_settings as _tp_sys_settings
    from app.services.drama_episode_slot import read_allow_hdr_variants_coexist
    from app.services.drama_quality_policy import normalize_quality_state, resolve_effective_quality_policy
    from app.services.magic_regex import get_enabled_magic_regex_map
    from app.services.monitor_organize.identify_words import get_global_identify_words
    from app.services.system_settings import get_drama_quality_policy

    account_name = str(getattr(task, "account_name", "") or "").strip() or None
    task_spec = {"shareurl": shareurl, "account_name": account_name or ""}
    mgr: DatabaseAccountManager | None = None
    adapter = None
    if adapter_override is not None:
        adapter = adapter_override
        resolved_account_name = account_name or "override"
    else:
        mgr = DatabaseAccountManager(db, no_login=True)
        preview_adapter = mgr.get_adapter_for_task(task_spec, allow_inactive=True)
        resolved_account_name = str(getattr(preview_adapter, "account_name", None) or account_name or drive_type)

    options = drama_destination_options(extra)
    dedup_enabled = dedup_enabled and not options["allow_multi_version_coexist"]
    task_tmdb_id = getattr(task, "tmdb_id", None)
    task_media_type = getattr(task, "tmdb_media_type", None)
    mt_norm = str(task_media_type or "").strip().lower()
    tmdb_genres: Any = None
    tmdb_series_title: str | None = None
    tmdb_tv_seasons = getattr(task, "tmdb_tv_seasons", None)
    tmdb_tv_seasons_full: list[dict[str, Any]] | None = None
    tmdb_year = None
    if task_tmdb_id and mt_norm in ("tv", "movie"):
        raw_tmdb_payload = (
            db.execute(
                select(TMDBMediaCache.payload_json)
                .where(TMDBMediaCache.media_type == mt_norm, TMDBMediaCache.tmdb_id == int(task_tmdb_id))
                .order_by(TMDBMediaCache.updated_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        if raw_tmdb_payload:
            try:
                parsed_tp = json.loads(raw_tmdb_payload)
                if isinstance(parsed_tp, dict):
                    tmdb_genres = parsed_tp.get("genres")
                    raw_title = (parsed_tp.get("name") if mt_norm == "tv" else parsed_tp.get("title")) or parsed_tp.get("name") or parsed_tp.get("title")
                    tmdb_series_title = str(raw_title or "").strip() or None
                    if mt_norm == "tv":
                        tmdb_tv_seasons_full = parsed_tp.get("seasons_full") or parsed_tp.get("seasons")
                        tmdb_tv_seasons = parsed_tp.get("seasons") or tmdb_tv_seasons_full
                    elif str(parsed_tp.get("release_date") or "")[:4].isdigit():
                        tmdb_year = int(str(parsed_tp["release_date"])[:4])
            except (TypeError, ValueError) as exc:
                logger.debug("task_transfer_plan parse tmdb payload skipped: %s", exc)

    pref_accs = [
        str(x or "").strip()
        for x in (extra.get("preferred_accounts") if isinstance(extra.get("preferred_accounts"), list) else [])
        if str(x or "").strip()
    ]
    task_uid_str = str(getattr(task, "task_uid", "") or "").strip() or None
    from app.services.drama_cross_progress import active_account, covered_pairs

    if active_account(task):
        pref_accs = [resolved_account_name]
    existing_keys = (
        collect_library_existing_episodes(
            db, account_name=resolved_account_name, account_names=pref_accs or None, strm_root_dirs=ephemeral.readonly_roots(db),
            taskname=str(getattr(task, "taskname", "") or ""), tmdb_series_title=tmdb_series_title,
            tmdb_id=task_tmdb_id, media_type=task_media_type, task_uid=task_uid_str, savepath=getattr(task, "savepath", None),
        )
        if dedup_enabled
        else set()
    )
    effective_quality_policy = resolve_effective_quality_policy(get_drama_quality_policy(db), task_or_data=task, tmdb_genres=tmdb_genres)
    preview_quality_state = normalize_quality_state(extra.get("quality_state"))
    upgrade_policy_active = bool(effective_quality_policy.enabled and effective_quality_policy.mode in ("upgrade", "wait_then_upgrade"))
    existing_detailed = (
        collect_library_existing_episodes_detailed(
            db, account_name=resolved_account_name, account_names=pref_accs or None,
            taskname=str(getattr(task, "taskname", "") or ""), tmdb_series_title=tmdb_series_title,
            tmdb_id=task_tmdb_id, media_type=task_media_type, task_uid=task_uid_str, savepath=getattr(task, "savepath", None),
        )
        if dedup_enabled and upgrade_policy_active
        else {}
    )
    magic_regex_map = get_enabled_magic_regex_map(db)
    variety_mode_default = _tp_sys_settings.get_variety_episode_mode(db)
    fallback_remaining_bytes: int | None = None
    try:
        acc_row = db.execute(select(DriveAccount).where(DriveAccount.name == str(resolved_account_name or "").strip())).scalars().first()
        if acc_row is not None and getattr(acc_row, "profile_json", None):
            prof = json.loads(acc_row.profile_json)
            if isinstance(prof, dict) and prof.get("total_space") is not None and prof.get("used_space") is not None:
                t_sp, u_sp = int(prof["total_space"]), int(prof["used_space"])
                if t_sp > 0:
                    fallback_remaining_bytes = max(0, t_sp - u_sp)
    except Exception as exc:
        logger.debug("plan-transfer preload cached space skipped: %s", exc)

    words = get_global_identify_words(db)
    return {
        "episode_words": words, "order_bind": db.get_bind(),
        "cross_drive_pairs": covered_pairs(db, task, allow_current_upgrade=(
            options["allow_multi_version_coexist"] or extra.get("manual_full_upgrade")
        )),
        "account_name": account_name,
        "task_spec": task_spec,
        "mgr": mgr,
        "adapter": adapter,
        "resolved_account_name": resolved_account_name,
        "task_tmdb_id": task_tmdb_id,
        "task_media_type": task_media_type,
        "mt_norm": mt_norm,
        "tmdb_series_title": tmdb_series_title,
        "tmdb_tv_seasons_full": tmdb_tv_seasons_full,
        "tmdb_tv_seasons": tmdb_tv_seasons,
        "tmdb_year": tmdb_year,
        "rename_config": _preview_rename_config(db, extra) if tmdb_series_title and (
            options["allow_multi_version_coexist"] or options["auto_season_subdir"]
        ) else {},
        "existing_keys": existing_keys,
        "effective_quality_policy": effective_quality_policy,
        "preview_quality_state": preview_quality_state,
        "upgrade_policy_active": upgrade_policy_active,
        "existing_detailed": existing_detailed,
        "magic_regex_map": magic_regex_map,
        "variety_mode_default": variety_mode_default,
        "fallback_remaining_bytes": fallback_remaining_bytes,
        "allow_hdr_variants_coexist": read_allow_hdr_variants_coexist(db),
        "global_words": words,
    }


def _dest_exists_or_slot_hit(
    mr: MagicRename,
    *,
    origin_name: str,
    target_name: str,
    dest_names: list[str],
    ignore_ext: bool,
    is_video: bool,
    rel_dir_hint: str,
    full_path: str,
    task_title: str,
    media_type: str,
    allow_hdr: bool,
    global_words: Any = None,
    destination: Any = None,
) -> str | None:
    if destination is not None:
        return "目标目录已存在相同版本" if destination.contains_version(origin_name, target_name) else None
    if mr.is_exists(target_name, dest_names, ignore_ext):
        return "目标目录已存在同名文件"
    if is_video and dest_names:
        from app.services.drama_episode_slot import find_dest_slot_collision

        hit, slot = find_dest_slot_collision(
            origin_name, target_name, dest_file_list=dest_names,
            parent_dir=rel_dir_hint, full_path=full_path,
            task_tmdb_title=task_title, media_type=media_type,
            allow_hdr_variants_coexist=allow_hdr,
            global_words=global_words,
        )
        if hit is not None:
            return f"目标目录已存在同集（异名/跨格式命中 {slot.ep_key or hit.get('file_name', '')}）"
    return None


def plan_drama_task_transfer(
    db: Session | None,
    task: Any,
    *,
    adapter_override: Any = None,
    dest_file_names_override: list[str] | None = None,
    now_utc: datetime | None = None,
    force_bypass_quality_wait: bool = False,
    _preloaded_ctx: dict[str, Any] | None = None,
    _session_factory: Any = None,
) -> dict[str, Any]:
    """F-087: 只读计算追剧/订阅任务本次运行将转存的文件与体积（不落盘、不建目录、不调用 save_file）。"""
    if db is not None and ephemeral.is_linkless_autosource(task):
        task = _snapshot_task_obj(task)
        if result := ephemeral.preview(db, task, adapter_override, now_utc):
            return result
    raw_count = getattr(task, "preview_candidate_count", None)
    shareurl = sanitize_shareurl(getattr(task, "shareurl", ""))
    if not shareurl:
        assert db is not None
        return _preview_zero_link_drama_transfer(db, task, now_utc=now_utc)

    task = _snapshot_task_obj(task)
    plan = _DramaTransferPreview(task, shareurl, db, adapter_override, _preloaded_ctx)
    plan._list_files(task, dest_file_names_override)
    plan._collect(now_utc, force_bypass_quality_wait)
    plan._choose_candidates(task)
    result = plan._summary(task, db, _session_factory, readonly=raw_count is not None)
    if raw_count is not None:
        result.update(shareurl="", candidate_count=raw_count, verified_file_count=result["total_share_files"])
    return result


class _DramaTransferPreview(TransferPlanInputsMixin, TransferPlanResultsMixin):
    """Per-request context for the read-only transfer plan."""

    def __init__(self, task, shareurl, db, adapter_override, _preloaded_ctx):
        self.shareurl = shareurl
        self.drive_type = AdapterRegistry.detect_drive_type(shareurl)
        if not self.drive_type or self.drive_type == "magnet":
            raise bad_request("TASK_SHAREURL_UNSUPPORTED", f"暂不支持对该链接类型执行转存预演（{self.drive_type or 'unknown'}）")

        self.extra: dict[str, Any] = {}
        if getattr(task, "extra_json", None):
            try:
                parsed_extra = json.loads(task.extra_json)
                if isinstance(parsed_extra, dict):
                    self.extra = parsed_extra
            except (TypeError, ValueError) as exc:
                logger.debug("task_transfer_plan invalid extra_json: %s", exc)

        addition: dict[str, Any] = {}
        if getattr(task, "addition_json", None):
            try:
                parsed_add = json.loads(task.addition_json)
                if isinstance(parsed_add, dict):
                    addition = parsed_add
            except Exception as exc:
                logger.debug("task_transfer_plan parse addition_json skipped: %s", exc)
                addition = {}
        auto_unarchive_cfg = addition.get("auto_unarchive") if isinstance(addition.get("auto_unarchive"), dict) else {}

        self.options = drama_destination_options(self.extra)
        self.coexist = self.options["allow_multi_version_coexist"]
        self.dedup_enabled = not self.coexist and bool(self.extra.get("dedup_library_episodes", True))
        self.allow_archives = bool(self.extra.get("auto_unzip") or self.extra.get("include_archives") or auto_unarchive_cfg.get("enable"))
        only_after_episode = self.extra.get("only_after_episode")
        only_after_season = self.extra.get("only_after_season")
        try:
            self.only_after_int = int(only_after_episode) if only_after_episode not in (None, "", 0, "0") else None
        except (TypeError, ValueError):
            self.only_after_int = None
        try:
            self.only_after_season_int = int(only_after_season) if only_after_season not in (None, "", 0, "0") else None
        except (TypeError, ValueError):
            self.only_after_season_int = None


        if _preloaded_ctx is not None:
            self.db_ctx = _preloaded_ctx
        else:
            assert db is not None
            self.db_ctx = _preload_link_plan_db_context(
                db, task, shareurl=shareurl, drive_type=self.drive_type, extra=self.extra, dedup_enabled=self.dedup_enabled, adapter_override=adapter_override,
            )
            try:
                db.commit()
            except Exception as exc:
                logger.debug("task_transfer_plan preload commit failed: %s", exc)
                db.rollback()

        self.account_name = self.db_ctx["account_name"]
        self.task_spec = self.db_ctx["task_spec"]
        self.mgr = self.db_ctx["mgr"]
        self.adapter = self.db_ctx["adapter"]
        self.resolved_account_name = self.db_ctx["resolved_account_name"]
        self.task_tmdb_id = self.db_ctx["task_tmdb_id"]
        self.task_media_type = self.db_ctx["task_media_type"]
        self.mt_norm = self.db_ctx["mt_norm"]
        self.tmdb_series_title = self.db_ctx["tmdb_series_title"]
        self.tmdb_tv_seasons_full = self.db_ctx["tmdb_tv_seasons_full"]
        self.destination_data = dict(self.options, savepath=task.savepath, tmdb_media_type=self.mt_norm, ignore_extension=task.ignore_extension,
                                     tmdb_tv_seasons=self.db_ctx.get("tmdb_tv_seasons") or self.tmdb_tv_seasons_full)
        self.orders = episode_groups.DramaOrders(task, words=self.db_ctx.get("episode_words"), seasons=self.tmdb_tv_seasons_full)
        if self.orders.tid and self.db_ctx.get("order_bind") is not None:
            with Session(self.db_ctx["order_bind"]) as reader:
                self.orders.source = episode_groups.group_source(reader)
        self.order_failure = ""
        self.existing_keys = self.db_ctx["existing_keys"]
        self.effective_quality_policy = self.db_ctx["effective_quality_policy"]
        self.preview_quality_state = self.db_ctx["preview_quality_state"]
        self.manual_full_upgrade = bool(self.extra.get("manual_full_upgrade"))
        self.upgrade_policy_active = not self.coexist and self.db_ctx["upgrade_policy_active"]
        self.existing_detailed = self.db_ctx["existing_detailed"]
        self.magic_regex_map = self.db_ctx["magic_regex_map"]
        self.variety_mode_default = self.db_ctx["variety_mode_default"]
        self.fallback_remaining_bytes = self.db_ctx["fallback_remaining_bytes"]
        self.allow_hdr_coexist = bool(self.db_ctx.get("allow_hdr_variants_coexist", False))

    def _upgrade_metas(self, destination, name, target_name, parent, full_path):
        from app.extensions.runtime.drama_orchestrator.destinations import destination_upgrade_metas
        from app.services.drama_episode_slot import lookup_existing_metas_unified

        title = self.tmdb_series_title or self.taskname_str
        existing = lookup_existing_metas_unified(
            self.existing_detailed, origin_name=name, target_name=target_name,
            parent_dir=parent, full_path=full_path, task_tmdb_title=title, media_type=self.eff_media_type,
            allow_hdr_variants_coexist=self.allow_hdr_coexist, global_words=self.db_ctx.get("global_words"),
        )
        if existing or not self.destinations.auto or not destination.items:
            return existing
        base = self.destination_data["savepath"].rstrip("/")
        return destination_upgrade_metas(
            name, target_name, dest_items=destination.items, dest_dir=f"{base}/{destination.relative}",
            parent_dir=parent, full_path=full_path, task_title=title, media_type=self.eff_media_type,
            allow_hdr=self.allow_hdr_coexist, account_name=self.resolved_account_name,
            account_id=getattr(self.adapter, "account_id", None), drive_type=self.drive_type,
        )

    def _consider(self, f, name, slot_name, target_name, size, is_video, rel_dir_hint, now_utc, force_bypass_quality_wait):
        from app.services.drama_cross_progress import already_covered
        from app.services.drama_quality_policy import derive_episode_key, evaluate_episode_quality_decision

        if is_video and already_covered(self.db_ctx.get("cross_drive_pairs"), target_name, name, rel_dir_hint):
            self.skipped_library += 1
            self.skipped_items.append({"name": name, "size": size, "reason": "该集已保存在可用媒体目录中",
                                       "category": "library_dedup", "action": "skip_existing"})
            return
        destination = self.destinations.resolve(target_name, name, f.get("dest_relative_path", ""))
        target_name = self.destinations.target_name(target_name)
        if self.destinations.auto or self.coexist:
            f["target_subdir"] = destination.relative
        # v2.59.0 Stage 2: 洗版模式且库内存在详细元数据时，先守 only_after_episode，再交由画质洗版引擎决策
        if is_video and self.upgrade_policy_active and (self.existing_detailed or self.destinations.auto):
            if self.only_after_int is not None or self.only_after_season_int is not None:
                skip_after, after_reason = should_skip_by_episode_dedup(
                    slot_name, existing_keys=set(), only_after_episode=self.only_after_int,
                    only_after_season=self.only_after_season_int, file_size=size,
                    task_tmdb_id=self.task_tmdb_id, media_type=self.task_media_type, taskname=self.taskname_str,
                    full_path=str(f.get("rel_path") or ""), task_tmdb_title=self.tmdb_series_title or self.taskname_str,
                )
                if skip_after:
                    self.skipped_library += 1
                    self.skipped_items.append({"name": name, "size": size, "reason": after_reason or "集号小于设定起点", "category": "library_dedup", "action": "skip_existing"})
                    return
            ep_key = destination.quality_key(slot_name) if self.destinations.auto else None
            ep_key = ep_key or derive_episode_key(slot_name, media_type=self.eff_media_type, taskname=self.taskname_str)
            ep_existing_metas = self._upgrade_metas(destination, name, target_name, rel_dir_hint, str(f.get("rel_path") or ""))
            if ep_existing_metas:
                if self.mr.is_exists(name, destination.names, self.ignore_ext):
                    self.skipped_dest += 1
                    self.skipped_items.append({"name": name, "size": size, "reason": "目标目录已存在同名文件", "category": "dest_exists", "action": "skip_existing"})
                    return
                q_dec = evaluate_episode_quality_decision(
                    name,
                    file_size=size,
                    policy=self.effective_quality_policy,
                    quality_state=self.preview_quality_state,
                    now_utc=now_utc,
                    existing_in_library=True,
                    existing_metas=ep_existing_metas,
                    manual_full_upgrade=self.manual_full_upgrade,
                    force_bypass_quality_wait=force_bypass_quality_wait,
                    ep_key=ep_key,
                    media_type=self.task_media_type,
                    taskname=self.taskname_str,
                    parent_path=rel_dir_hint or None,
                    context_hint=self.taskname_str or None,
                    mutate_state=False,
                )
                if q_dec.action in ("skip_cam_blocked", "skip_oversize", "skip_dv_excluded"):
                    self.skipped_quality += 1
                    self.skipped_items.append(
                        {
                            "name": name,
                            "size": size,
                            "reason": q_dec.reason,
                            "category": "quality_filter",
                            "action": q_dec.action,
                            "ep_key": q_dec.ep_key,
                            "quality": q_dec.quality.label,
                            "quality_label": q_dec.quality.label,
                        }
                    )
                    return
                if q_dec.action in ("skip_existing", "skip_existing_quality_ok"):
                    self.skipped_library += 1
                    self.skipped_items.append(
                        {
                            "name": name,
                            "size": size,
                            "reason": q_dec.reason,
                            "category": "library_dedup",
                            "action": q_dec.action,
                            "ep_key": q_dec.ep_key,
                            "quality": q_dec.quality.label,
                            "quality_label": q_dec.quality.label,
                        }
                    )
                    return
                self.quality_video_candidates.append(
                    {
                        "file": f,
                        "target_name": target_name,
                        "decision": q_dec,
                    }
                )
                return

        if self.dedup_enabled or self.only_after_int is not None or self.only_after_season_int is not None:
            skip_ep, reason = should_skip_by_episode_dedup(
                slot_name, existing_keys=self.existing_keys if self.dedup_enabled else set(),
                only_after_episode=self.only_after_int, only_after_season=self.only_after_season_int,
                file_size=size, task_tmdb_id=self.task_tmdb_id, media_type=self.task_media_type, taskname=self.taskname_str,
                full_path=str(f.get("rel_path") or ""), task_tmdb_title=self.tmdb_series_title or self.taskname_str,
            )
            if skip_ep:
                self.skipped_library += 1
                self.skipped_items.append({"name": name, "size": size, "reason": reason or "目标媒体库已存在", "category": "library_dedup", "action": "skip_existing"})
                return
        dest_hit_reason = _dest_exists_or_slot_hit(
            self.mr, origin_name=name, target_name=target_name, dest_names=destination.names, ignore_ext=self.ignore_ext,
            is_video=is_video, rel_dir_hint=rel_dir_hint, full_path=str(f.get("rel_path") or ""),
            task_title=self.tmdb_series_title or self.taskname_str, media_type=self.eff_media_type, allow_hdr=self.allow_hdr_coexist,
            global_words=self.db_ctx.get("global_words"), destination=destination if self.coexist else None,
        )
        if dest_hit_reason:
            self.skipped_dest += 1
            self.skipped_items.append({"name": name, "size": size, "reason": dest_hit_reason, "category": "dest_exists",
                                       "action": "skip_existing", **self._target_path_fields(f, target_name)})
            return
        if is_video and self.effective_quality_policy.enabled:
            q_dec = evaluate_episode_quality_decision(
                name,
                file_size=size,
                policy=self.effective_quality_policy,
                quality_state=self.preview_quality_state,
                now_utc=now_utc,
                existing_in_library=False,
                ep_key=destination.quality_key(name) if self.destinations.auto else None,
                force_bypass_quality_wait=force_bypass_quality_wait,
                media_type=self.task_media_type,
                taskname=self.taskname_str,
                parent_path=rel_dir_hint or None,
                context_hint=self.taskname_str or None,
                mutate_state=False,
            )
            if q_dec.action in ("skip_cam_blocked", "skip_oversize", "skip_dv_excluded"):
                self.skipped_quality += 1
                self.skipped_items.append(
                    {
                        "name": name,
                        "size": size,
                        "reason": q_dec.reason,
                        "category": "quality_filter",
                        "action": q_dec.action,
                        "ep_key": q_dec.ep_key,
                        "quality": q_dec.quality.label,
                        "quality_label": q_dec.quality.label,
                    }
                )
                return
            if self.coexist and q_dec.action != "wait_higher_quality":
                destination.reserve_version(target_name, name)
            self.quality_video_candidates.append(
                {
                    "file": f,
                    "target_name": target_name,
                    "decision": q_dec,
                }
            )
            return
        if self.coexist:
            destination.reserve_version(target_name, name)
        self.transfer_bytes += size
        self.to_transfer.append(
            {
                "fid": f["fid"],
                "name": name,
                "target_name": target_name,
                "rel_path": f["rel_path"],
                **self._target_path_fields(f, target_name),
                "size": size,
                "is_video": is_video,
                "action": "save",
                "ep_key": None,
                "quality": None,
                "quality_label": None,
            }
        )


def plan_drama_task_transfer_short_session(
    task_id: int,
    *,
    session_factory: Any = None,
) -> dict[str, Any]:
    """v3.3.1: 真三段式短会话预演（Phase 1 短读关连接 → 无 DB 执行多源搜索/分享树 I/O → 按需短写）。"""
    from app.db.session import SessionLocal
    from app.services import drama_source_reputation, resource_search
    from app.services.drama_quality_policy import resolve_effective_quality_policy
    from app.services.system_settings import get_drama_quality_policy
    from app.services.tasks import get_task

    sf = session_factory or SessionLocal
    with sf() as db:
        task = get_task(db, task_id)
        task_snap = _snapshot_task_obj(task)
        if ephemeral.is_linkless_autosource(task):
            if result := ephemeral.preview(db, task_snap, None, None, short_session=True):
                return result
        shareurl = sanitize_shareurl(task_snap.shareurl)
        extra: dict[str, Any] = {}
        if task_snap.extra_json:
            try:
                parsed_extra = json.loads(task_snap.extra_json)
                if isinstance(parsed_extra, dict):
                    extra = parsed_extra
            except (TypeError, ValueError):
                extra = {}
        if not shareurl:
            keyword = str(task_snap.taskname or "").strip()
            if not keyword:
                raise bad_request("TASK_SHAREURL_EMPTY", "该任务当前没有分享链接与关键词，无法执行转存预演")
            pref_accs, _acc_map, ordered_drives, _bonus = drama_source_reputation.compute_effective_drive_priority_map(
                db, task_snap, extra
            )
            eff_qp = resolve_effective_quality_policy(get_drama_quality_policy(db), task_or_data=task_snap)
            zero_ctx = {
                "keyword": keyword,
                "pref_accs": pref_accs,
                "ordered_drives": list(ordered_drives),
                "magnet_enabled": bool(extra.get("magnet_fallback_enabled")),
                "dedup_enabled": bool(extra.get("dedup_library_episodes", True)),
                "eff_qp": eff_qp,
            }
            link_ctx = None
        else:
            drive_type = AdapterRegistry.detect_drive_type(shareurl)
            if not drive_type or drive_type == "magnet":
                raise bad_request("TASK_SHAREURL_UNSUPPORTED", f"暂不支持对该链接类型执行转存预演（{drive_type or 'unknown'}）")
            link_ctx = _preload_link_plan_db_context(
                db, task_snap, shareurl=shareurl, drive_type=drive_type, extra=extra,
                dedup_enabled=bool(extra.get("dedup_library_episodes", True)),
            )
            zero_ctx = None

    # DB 会话已完全关闭（active_conns == 0），安全执行全部外网检索或网盘分享树 I/O
    if zero_ctx is not None:
        drive_types = list(zero_ctx["ordered_drives"])
        if zero_ctx["magnet_enabled"] and "magnet" not in drive_types:
            drive_types.append("magnet")
        suggestions, _tok_updated, search_msg = resource_search.fetch_task_suggestions(
            None,
            keyword=zero_ctx["keyword"],
            deep=0,
            drive_types=drive_types or None,
            tmdb_id=task_snap.tmdb_id,
            media_type=task_snap.tmdb_media_type,
            session_factory=sf,
            persist_tokens=False,
        )
        return _build_zero_link_preview_payload(
            task_id=int(task_snap.id),
            keyword=zero_ctx["keyword"],
            savepath=str(task_snap.savepath or ""),
            account_name=(zero_ctx["pref_accs"][0] if zero_ctx["pref_accs"] else str(task_snap.account_name or "")),
            dedup_enabled=bool(zero_ctx["dedup_enabled"]),
            eff_qp=zero_ctx["eff_qp"],
            suggestions=suggestions,
            search_msg=search_msg,
        )

    return plan_drama_task_transfer(None, task_snap, _preloaded_ctx=link_ctx, _session_factory=sf)
