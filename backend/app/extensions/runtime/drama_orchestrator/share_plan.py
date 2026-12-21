"""v2.66.0: 追剧分享内容筛选、TMDB 季集匹配、重命名规则与转存计划生成。"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any, Iterable

from natsort import natsorted

from app.extensions.runtime.drama_orchestrator.common import (
    DramaPlanItem, SkipTask,
    _get_fid,
    _get_fid_token,
    _get_name,
    _get_updated_at,
    _has_file_extension,
    _is_archive_name,
    _is_dir,
    _is_video_name,
    _normalize_name,
)
from app.extensions.runtime.drama_orchestrator.share_plan_stage import DramaSharePlanStageMixin
from app.extensions.runtime.magic_rename import MagicRename
from app.services.media_parser import extract_existing_dest_episodes, summarize_directory_episodes

logger = logging.getLogger(__name__)


def apply_start_anchor(self, share_files):
    from app.services.drama_progress_marks import runtime_anchor
    from app.services.drama_start_anchor import AnchorDecision, anchor_candidates, resolve_start_anchor

    data = self.task_data
    prior = data.get("_prior_anchor") or runtime_anchor(data)
    self._start_anchor = None
    if data.get("startfid") or data.get("_anchor_primary") or prior:
        primary = data.get("_anchor_primary") or data.get("shareurl")
        if not prior and not data.get("startfid"):
            prior = AnchorDecision("unresolved")
        decision = resolve_start_anchor(dict(data, share_identity=primary), data.get("shareurl"), share_files, prior)
        if decision.state != "verified" and not (decision.state == "invalidated" and decision.pair):
            data["anchor_pending"] = True
            raise SkipTask(f"{decision.reason} 起始文件待确认，已暂停自动转存")
        data.pop("anchor_pending", None)
        if decision.state == "verified":
            data["_prior_anchor"] = decision
        self._start_anchor = decision
        share_files = anchor_candidates(share_files, decision, data.get("extra") or {})
    return share_files


class DramaSharePlanMixin(DramaSharePlanStageMixin):
    coexist = False

    def _allow_archives_for_task(self) -> bool:
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        addition = self.task_data.get("addition") if isinstance(self.task_data.get("addition"), dict) else {}
        unarchive_cfg = addition.get("auto_unarchive") if isinstance(addition.get("auto_unarchive"), dict) else {}
        return bool(extra.get("auto_unzip") or extra.get("include_archives") or unarchive_cfg.get("enable"))

    def _selected_fid_set(self) -> set[str] | None:
        """一次性「按勾选文件转存」白名单（来自预览弹窗 extra.selected_fids，不持久化到任务配置）。"""
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        from app.schemas.task import validate_selection
        return set(validate_selection(extra)["selected_fids"]) if "selected_fids" in extra else None

    def _task_exclude_keywords(self) -> list[str]:
        from app.services.monitor_organize.episode_seq import normalize_exclude_keywords

        if "exclude_keywords" in self.task_data and self.task_data.get("exclude_keywords") is not None:
            return normalize_exclude_keywords(self.task_data.get("exclude_keywords"))
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        return normalize_exclude_keywords(extra.get("exclude_keywords"))

    def _task_tmdb_season_skip_unmatched(self) -> bool:
        raw_top = self.task_data.get("tmdb_season_skip_unmatched")
        if isinstance(raw_top, bool):
            return raw_top
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        raw_extra = extra.get("tmdb_season_skip_unmatched")
        return raw_extra if isinstance(raw_extra, bool) else False

    def _should_skip_tmdb_season_unmatched(
        self,
        file_name: str,
        *,
        parent_dir: str = "",
        variety_episode_mode: str | None = None,
        tmdb_media_type: str | None = None,
        tv_seasons_full: list[dict[str, Any]] | None = None,
        tmdb_title: str = "",
    ) -> bool:
        """v2.60.4: 仅当 tmdb_season 模式 + 上游非空季集表 + 0 候选未匹配时返回 True；
        有候选的 ambiguous/needs_confirm 正片与上游空数据均返回 False（绝不误扔正片）。"""
        if not self._task_tmdb_season_skip_unmatched():
            return False
        eff_mode = str(variety_episode_mode or self.task_data.get("variety_episode_mode") or "").strip().lower()
        if eff_mode != "tmdb_season":
            return False
        mt = str(tmdb_media_type or self.task_data.get("tmdb_media_type") or "").strip().lower()
        if mt == "movie":
            return False
        seasons_full = tv_seasons_full if tv_seasons_full is not None else self.task_data.get("tmdb_tv_seasons_full")
        if not isinstance(seasons_full, list) or not seasons_full:
            return False
        from app.services.monitor_organize.tmdb_season_matcher import TmdbEpisodeIndex, match_file_to_tmdb_episode

        cache_key = (id(seasons_full), str(tmdb_title or "").strip())
        idx_cache: dict[tuple[int, str], Any] = getattr(self, "_tmdb_season_idx_cache", None) or {}
        idx_obj = idx_cache.get(cache_key)
        if idx_obj is None:
            idx_obj = TmdbEpisodeIndex(seasons_full, show_title=str(tmdb_title or "").strip())
            idx_cache[cache_key] = idx_obj
            self._tmdb_season_idx_cache = idx_cache
        # 上游空数据 Fail-Safe：0 集时绝不跳过
        if not idx_obj.all_episodes:
            return False
        res = match_file_to_tmdb_episode(idx_obj, file_name, parent_dir=parent_dir)
        return (not res.matched) and (res.season is None or res.episode is None)


    def _build_dir_parse_summary(self, items: list[dict[str, Any]], parent_dir: str) -> tuple[list[str], DirEpisodeSummary | None]:
        names = [_get_name(x) for x in items if not _is_dir(x) and _is_video_name(_get_name(x))]
        return names, (summarize_directory_episodes(names, parent_dir=parent_dir) if names else None)


    def _compile_subdir_file_pattern(self) -> re.Pattern[str] | None:
        """子目录内容过滤规则：子目录内文件沿用任务 pattern（含魔法正则转换）过滤"""
        pattern = str(self.task_data.get("pattern") or "")
        replace = str(self.task_data.get("replace") or "")
        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(str(self.task_data.get("taskname") or ""))
        pattern, _replace = mr.magic_regex_conv(pattern, replace)
        if not str(pattern or "").strip():
            return None
        from app.core.net_safety import safe_compile_regex

        try:
            return safe_compile_regex(pattern, max_length=512)
        except (re.error, ValueError) as exc:
            self._line(f"提示: pattern 正则不合法或不安全，子目录内容不做过滤 pattern={pattern} ({exc})")
            return None

    def _iter_files(self, items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for raw in items:
            if _is_dir(raw):
                continue
            fid = _get_fid(raw)
            name = _get_name(raw)
            if not fid or not name:
                continue
            if not _has_file_extension(name):
                self._line(f"跳过: 无扩展名文件 {name}")
                continue
            result.append(raw)
        return result

    def _plan_transfer(self, *, share_files: list[dict[str, Any]], dest_file_list: list[dict[str, Any]]) -> list[DramaPlanItem]:
        taskname = str(self.task_data.get("taskname") or "")
        pattern = str(self.task_data.get("pattern") or "")
        replace = str(self.task_data.get("replace") or "")
        ignore_extension = bool(self.task_data.get("ignore_extension"))
        update_subdir = str(self.task_data.get("update_subdir") or "").strip()
        try:
            start_index = int(self.task_data.get("sort_index") or 1)
        except (TypeError, ValueError):
            start_index = 1

        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(taskname)
        pattern, replace = mr.magic_regex_conv(pattern, replace)
        from app.core.net_safety import safe_compile_regex

        filter_only_mode = bool(pattern.strip()) and not bool(replace.strip())
        compiled_search = safe_compile_regex(pattern, max_length=512) if pattern else None
        compiled_subdir = safe_compile_regex(update_subdir, max_length=512) if update_subdir else None
        disable_guessit_fallback = bool(self.task_data.get("disable_guessit_tmdb_fallback_rename") or False)
        tmdb_series_title = str(self.task_data.get("tmdb_series_title") or "").strip() or None
        tmdb_tv_seasons = self.task_data.get("tmdb_tv_seasons") if isinstance(self.task_data.get("tmdb_tv_seasons"), list) else None
        tmdb_tv_seasons_full = (
            self.task_data.get("tmdb_tv_seasons_full")
            if isinstance(self.task_data.get("tmdb_tv_seasons_full"), list)
            else None
        )
        tmdb_year = int(self.task_data.get("tmdb_year")) if isinstance(self.task_data.get("tmdb_year"), int) else None
        tmdb_media_type = str(self.task_data.get("tmdb_media_type") or "").strip().lower()

        def _to_ts(v):
            try:
                return float(v)
            except Exception as exc:
                logger.debug("解析文件时间戳失败 %r: %s", v, exc)
                return None

        from .destinations import DramaDestinations

        self.destinations = DramaDestinations(self.task_data, dest_file_list, self._ls_dir)
        dest_filename_list = self.destinations.root.names

        selected_fids = self._selected_fid_set()
        if selected_fids is not None:
            matched_files = [raw for raw in share_files if str(_get_fid(raw)).strip() in selected_fids]
            self._line(f"按勾选文件筛选：已勾选 {len(selected_fids)} 项，当前目录命中 {len(matched_files)} 项")
            share_files = matched_files

        # P2-6: 明确输出本次追剧命中的重命名策略，避免用户困惑 Guessit/TMDB 兜底为何未生效
        v_mode_log = str(self.task_data.get("variety_episode_mode") or "per_period").strip()
        if filter_only_mode:
            self._line(f"命名策略: 仅正则过滤不改名（pattern={pattern!r}，replace 为空；已跳过 TMDB/Guessit 兜底重命名）")
        elif (not disable_guessit_fallback) and (not pattern.strip()) and (not replace.strip()) and bool(tmdb_series_title):
            self._line(f"命名策略: TMDB/Guessit 自动重命名（片名={tmdb_series_title}，综艺模式={v_mode_log}）")
        elif (not pattern.strip()) and (not replace.strip()) and not tmdb_series_title:
            self._line("命名策略: 原名转存（任务未关联 TMDB，不触发 Guessit 兜底重命名）")
        elif disable_guessit_fallback and (not pattern.strip()) and (not replace.strip()):
            self._line("命名策略: 原名转存（全站已关闭 Guessit 兜底重命名开关）")

        root_parent_ctx = str(getattr(self, "_share_title", "") or self.task_data.get("savepath") or taskname or "").strip()
        root_video_names, root_dir_summary = self._build_dir_parse_summary(share_files, root_parent_ctx)
        candidates = self._plan_transfer_collect_candidates(
            share_files=share_files,
            dest_filename_list=dest_filename_list,
            mr=mr,
            taskname=taskname,
            pattern=pattern,
            replace=replace,
            ignore_extension=ignore_extension,
            filter_only_mode=filter_only_mode,
            compiled_search=compiled_search,
            compiled_subdir=compiled_subdir,
            disable_guessit_fallback=disable_guessit_fallback,
            tmdb_series_title=tmdb_series_title,
            tmdb_tv_seasons=tmdb_tv_seasons,
            tmdb_tv_seasons_full=tmdb_tv_seasons_full,
            tmdb_year=tmdb_year,
            tmdb_media_type=tmdb_media_type,
            selected_fids=selected_fids,
            root_parent_ctx=root_parent_ctx,
            root_video_names=root_video_names,
            root_dir_summary=root_dir_summary,
            to_ts=_to_ts,
        )
        groups: dict[str, list[dict]] = {}
        for candidate in candidates:
            groups.setdefault(candidate["target_season_dir"], []).append(candidate)
        plan = []
        for relative, group in groups.items():
            plan.extend(self._plan_transfer_finalize_plan(
                candidates=group, dest_file_list=self.destinations.folder(relative).items,
                mr=mr, taskname=taskname, replace=replace, ignore_extension=ignore_extension,
                start_index=start_index, selected_fids=selected_fids, to_ts=_to_ts,
            ))
        return plan

    def _should_filter_out_root_file(
        self,
        origin_name: str,
        *,
        file_size: Any = None,
        selected_fids: set[str] | None,
        allow_archives: bool,
        task_exclude_kws: list[str],
        pattern: str,
        v_extra_pol: str,
        v_extra_kws: Any,
        tmdb_media_type: str,
        tmdb_tv_seasons_full: list[Any] | None,
        tmdb_series_title: str | None,
    ) -> bool:
        from app.services.library_episode_dedup import is_transfer_junk

        if selected_fids is None and is_transfer_junk(origin_name, allow_archives=allow_archives, file_size=file_size):
            self._line(f"跳过: 过滤非媒体/归档/引流广告文件 {origin_name}")
            return True
        if selected_fids is None and task_exclude_kws:
            from app.services.monitor_organize.episode_seq import match_exclude_keyword

            hit_ex_kw = match_exclude_keyword(origin_name, task_exclude_kws)
            if hit_ex_kw:
                self._line(f"跳过: 命中任务排除关键词「{hit_ex_kw}」 {origin_name}")
                return True
        if selected_fids is None and v_extra_pol == "exclude" and not pattern.strip():
            from app.extensions.runtime.guessit_fallback import check_variety_extra_excluded

            ex_hit, ex_kw = check_variety_extra_excluded(
                origin_name,
                variety_extra_policy=v_extra_pol,
                variety_extra_keywords=v_extra_kws if isinstance(v_extra_kws, (list, tuple)) else None,
            )
            if ex_hit:
                self._line(f"跳过: 已按同步综艺加更排除策略跳过（命中 {ex_kw}） {origin_name}")
                return True
        if (
            selected_fids is None
            and _is_video_name(origin_name)
            and self._should_skip_tmdb_season_unmatched(
                origin_name,
                parent_dir=str(self.task_data.get("taskname") or ""),
                variety_episode_mode=str(self.task_data.get("variety_episode_mode") or "").strip() or None,
                tmdb_media_type=tmdb_media_type,
                tv_seasons_full=tmdb_tv_seasons_full,
                tmdb_title=str(tmdb_series_title or ""),
            )
        ):
            self._line(f"跳过: TMDB 全季未匹配到任何候选剧集（已开启跳过未匹配） {origin_name}")
            return True
        return False

    def _plan_transfer_collect_candidates(
        self,
        *,
        share_files: list[dict[str, Any]],
        dest_filename_list: list[str],
        mr: MagicRename,
        taskname: str,
        pattern: str,
        replace: str,
        ignore_extension: bool,
        filter_only_mode: bool,
        compiled_search: Any,
        compiled_subdir: Any,
        disable_guessit_fallback: bool,
        tmdb_series_title: str | None,
        tmdb_tv_seasons: list[Any] | None,
        tmdb_tv_seasons_full: list[Any] | None,
        tmdb_year: int | None,
        tmdb_media_type: str,
        selected_fids: set[str] | None,
        root_parent_ctx: str,
        root_video_names: list[str],
        root_dir_summary: Any,
        to_ts: Any,
    ) -> list[dict[str, Any]]:
        task_exclude_kws = self._task_exclude_keywords()
        allow_archives = self._allow_archives_for_task()
        v_extra_pol = str(self.task_data.get("variety_extra_policy") or "").strip().lower()
        v_extra_kws = self.task_data.get("variety_extra_keywords")
        flat_parent_hint = str(getattr(self, "_share_title", "") or "").replace("\\", "/").replace("/", " ").strip()
        candidates: list[dict[str, Any]] = []
        for raw in share_files:
            fid = _get_fid(raw)
            origin_name = _get_name(raw)
            fid_token = _get_fid_token(raw)
            updated_at = _get_updated_at(raw)
            if not fid or not origin_name:
                continue
            if self.task_data.get("_cross_drive_trial") and not _is_video_name(origin_name):
                continue
            search_re = compiled_subdir if (compiled_subdir and _is_dir(raw)) else compiled_search
            if selected_fids is None and search_re and not search_re.search(origin_name):
                continue
            file_name_re = origin_name
            if not _is_dir(raw):
                if self._should_filter_out_root_file(
                    origin_name,
                    file_size=raw.get("size"),
                    selected_fids=selected_fids,
                    allow_archives=allow_archives,
                    task_exclude_kws=task_exclude_kws,
                    pattern=pattern,
                    v_extra_pol=v_extra_pol,
                    v_extra_kws=v_extra_kws,
                    tmdb_media_type=tmdb_media_type,
                    tmdb_tv_seasons_full=tmdb_tv_seasons_full,
                    tmdb_series_title=tmdb_series_title,
                ):
                    continue
                from app.services.monitor_organize.episode_groups import EpisodeOrderUnavailable

                try:
                    file_name_re = self._resolve_root_file_target_name(
                        origin_name=origin_name,
                        share_files=share_files,
                        dest_filename_list=dest_filename_list,
                        mr=mr,
                        pattern=pattern,
                        replace=replace,
                        filter_only_mode=filter_only_mode,
                        disable_guessit_fallback=disable_guessit_fallback,
                        tmdb_series_title=tmdb_series_title,
                        tmdb_tv_seasons=tmdb_tv_seasons,
                        tmdb_tv_seasons_full=tmdb_tv_seasons_full,
                        tmdb_year=tmdb_year,
                        tmdb_media_type=tmdb_media_type,
                        selected_fids=selected_fids,
                        allow_archives=allow_archives,
                        is_archive=_is_archive_name(origin_name),
                        v_extra_pol=v_extra_pol,
                        v_extra_kws=v_extra_kws,
                        root_parent_ctx=root_parent_ctx,
                        root_video_names=root_video_names,
                        root_dir_summary=root_dir_summary,
                    )
                except EpisodeOrderUnavailable as order_exc:
                    if str(order_exc).startswith("needs_confirm:"):
                        self._line(f"跳过（未匹配剧集组集号）: {origin_name}")
                        continue
                    raise
                if file_name_re is None:
                    continue
            dest = self.destinations.resolve(file_name_re, origin_name)
            file_name_re = self.destinations.target_name(file_name_re)
            cand_full_path = f"{root_parent_ctx}/{origin_name}" if root_parent_ctx else origin_name
            from app.services.drama_cross_progress import already_covered

            if selected_fids is None and already_covered(
                self.task_data.get("_cross_drive_pairs"), file_name_re, origin_name, root_parent_ctx,
            ):
                continue
            existing_metas = (
                self._lookup_library_existing_metas(
                    origin_name,
                    target_name=file_name_re,
                    parent_dir=root_parent_ctx,
                    full_path=cand_full_path,
                    dest_file_list=dest.items, dest_relative_path=dest.relative,
                )
                if selected_fids is None and not _is_dir(raw)
                else []
            )
            if self._should_skip_existing_root_candidate(
                origin_name=origin_name,
                file_name_re=file_name_re,
                raw=raw,
                existing_metas=existing_metas,
                dest_filename_list=dest.names, dest_file_list=dest.items, destination=dest,
                parent_dir=root_parent_ctx,
                full_path=cand_full_path,
                mr=mr,
                ignore_extension=ignore_extension,
                selected_fids=selected_fids,
            ):
                continue
            q_decision = (
                self._precheck_quality_gate(
                    origin_name=origin_name,
                    file_size=raw.get("size"),
                    context_label=origin_name,
                    existing_metas=existing_metas or None,
                    parent_path=flat_parent_hint,
                    context_hint=taskname, destination=dest,
                )
                if selected_fids is None and not _is_dir(raw)
                else None
            )
            if q_decision is not None and q_decision.action in (
                "skip_cam_blocked", "skip_oversize", "skip_dv_excluded",
                "skip_already_saved_ep", "skip_existing", "skip_existing_quality_ok",
            ):
                continue
            from app.services.drama_cross_progress import fingerprints
            candidates.append(
                {
                    "fid": fid,
                    "fid_token": fid_token,
                    "file_name": origin_name,
                    "file_name_re": file_name_re,
                    "target_season_dir": dest.relative,
                    "updated_at": updated_at,
                    "size": raw.get("size"),
                    "fingerprints": fingerprints(raw),
                    "dir": False,
                    "q_decision": q_decision,
                    "ep_key": q_decision.ep_key if q_decision is not None else None,
                    "quality_fallback": bool(q_decision is not None and q_decision.action == "save_wait_fallback"),
                    "replace_target": (
                        q_decision.replace_target
                        if (not self.coexist and q_decision is not None and q_decision.action == "upgrade_replace")
                        else None
                    ),
                    "quality_label": (
                        str(q_decision.quality.label)
                        if (q_decision is not None and q_decision.quality is not None)
                        else ""
                    ),
                }
            )
        return candidates

    def _should_skip_existing_root_candidate(
        self,
        *,
        origin_name: str,
        file_name_re: str,
        raw: dict[str, Any],
        existing_metas: list[Any],
        destination: Any = None,
        dest_filename_list: list[str],
        dest_file_list: list[dict[str, Any]] | None = None,
        parent_dir: str = "",
        full_path: str = "",
        mr: MagicRename,
        ignore_extension: bool,
        selected_fids: set[str] | None,
    ) -> bool:
        ignore_ext = ignore_extension and not _is_dir(raw)
        if self.coexist:
            if destination is None:
                from .destinations import Destination

                destination = Destination("", None, [{"file_name": n} for n in dest_filename_list], None, self.task_data["multi_version_label"])
            if destination.contains_version(origin_name, file_name_re):
                self._line(f"跳过: 目标目录已存在相同版本 {file_name_re}")
                return True
            if selected_fids is None and self._check_library_episode_dedup(
                origin_name, file_name_re, file_size=raw.get("size"), full_path=full_path,
            )[0]:
                return True
            return False
        # A previous save_file may have landed before the rename was issued.
        if origin_name != file_name_re and mr.is_exists(origin_name, dest_filename_list, ignore_ext):
            self._line(f"跳过: 目标目录已存在原名文件 {origin_name}")
            return True
        if selected_fids is None:
            relative = destination.relative if destination else ""
            if existing_metas:
                if self._is_history_transferred(origin_name=origin_name, target_name="", relative_dir=relative):
                    self._line(f"跳过: 历史已转存 origin={origin_name}")
                    return True
                skip_after, after_reason = self._check_library_episode_dedup(
                    origin_name, file_name_re, file_size=raw.get("size"), only_after_only=True, full_path=full_path,
                )
                if skip_after:
                    self._line(f"跳过: {after_reason} origin={origin_name}")
                    return True
                return bool(mr.is_exists(origin_name, dest_filename_list, ignore_ext))
            if self._is_history_transferred(origin_name=origin_name, target_name=file_name_re, relative_dir=relative):
                self._line(f"跳过: 历史已转存 origin={origin_name} target={file_name_re}")
                return True
            skip_ep, skip_ep_reason = self._check_library_episode_dedup(
                origin_name, file_name_re, file_size=raw.get("size"), full_path=full_path,
            )
            if skip_ep:
                self._line(f"跳过: {skip_ep_reason} origin={origin_name}")
                return True
            if mr.is_exists(file_name_re, dest_filename_list, ignore_ext):
                return True
            if not _is_dir(raw) and _is_video_name(origin_name) and (dest_file_list or dest_filename_list):
                from app.services.drama_episode_slot import find_dest_slot_collision

                hit_dest, hit_slot = find_dest_slot_collision(
                    origin_name,
                    file_name_re,
                    dest_file_list=(dest_file_list if dest_file_list is not None else dest_filename_list),
                    parent_dir=parent_dir,
                    full_path=full_path,
                    task_tmdb_title=str(self.task_data.get("tmdb_series_title") or self.task_data.get("taskname") or ""),
                    media_type=str(self.task_data.get("tmdb_media_type") or ""),
                    allow_hdr_variants_coexist=bool(self.task_data.get("allow_hdr_variants_coexist", False)),
                )
                if hit_dest is not None:
                    self._line(f"跳过: 目标目录已存在同集（异名/跨格式命中 {hit_slot.ep_key or hit_dest.get('file_name', '')}） origin={origin_name}")
                    return True
            return False
        if mr.is_exists(file_name_re, dest_filename_list, ignore_ext):
            self._line(f"跳过: 目标目录已存在同名文件 {file_name_re}")
            return True
        return False

    def _resolve_root_file_target_name(
        self,
        *,
        origin_name: str,
        share_files: list[dict[str, Any]],
        dest_filename_list: list[str],
        mr: MagicRename,
        pattern: str,
        replace: str,
        filter_only_mode: bool,
        disable_guessit_fallback: bool,
        tmdb_series_title: str | None,
        tmdb_tv_seasons: list[Any] | None,
        tmdb_tv_seasons_full: list[Any] | None,
        tmdb_year: int | None,
        tmdb_media_type: str,
        selected_fids: set[str] | None,
        allow_archives: bool,
        is_archive: bool,
        v_extra_pol: str,
        v_extra_kws: Any,
        root_parent_ctx: str,
        root_video_names: list[str],
        root_dir_summary: Any,
    ) -> str | None:
        if filter_only_mode:
            return origin_name
        if (not disable_guessit_fallback) and (not pattern.strip()) and (not replace.strip()) and bool(tmdb_series_title):
            if selected_fids is None and not _is_video_name(origin_name) and not (allow_archives and is_archive):
                self._line(f"跳过: guessit 兜底仅处理视频文件 {origin_name}")
                return None
            try:
                from app.extensions.runtime.guessit_fallback import guessit_media_target

                target = guessit_media_target(
                    origin_name, media_type=tmdb_media_type, tmdb_title=tmdb_series_title, tmdb_year=tmdb_year,
                    tmdb_id=self.task_data.get("tmdb_id"),
                    tv_seasons=tmdb_tv_seasons, tv_seasons_full=tmdb_tv_seasons_full,
                    tv_rename_template=str(self.task_data.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
                    movie_rename_template=str(self.task_data.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
                    variety_episode_mode=str(self.task_data.get("variety_episode_mode") or "").strip() or None,
                    variety_extra_policy=v_extra_pol or None,
                    variety_extra_keywords=v_extra_kws if isinstance(v_extra_kws, (list, tuple)) else None,
                    global_identify_rules=self.task_data.get("global_identify_rules") if isinstance(self.task_data.get("global_identify_rules"), list) else None,
                    trace_tag="drama_plan", parent_dir=root_parent_ctx, sibling_names=root_video_names, dir_summary=root_dir_summary,
                    existing_dest_episodes=(self.destinations.resolve(origin_name, origin_name).episode_pairs()
                                            if self.destinations and self.destinations.auto else extract_existing_dest_episodes(dest_filename_list)),
                )
                if not target and bool((self.task_data.get("extra") or {}).get("ai_fallback_enabled")):
                    from app.extensions.runtime.guessit_fallback import resolve_drama_ai_fallback_target

                    ai_circuit = self.task_data.setdefault("_drama_ai_circuit", {"failures": 0})
                    target = resolve_drama_ai_fallback_target(
                        origin_name,
                        media_type=tmdb_media_type,
                        tmdb_id=self.task_data.get("tmdb_id"),
                        tmdb_title=tmdb_series_title,
                        tmdb_year=tmdb_year,
                        parent_dir=str(self.task_data.get("taskname") or ""),
                        tv_rename_template=str(self.task_data.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
                        movie_rename_template=str(self.task_data.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
                        sibling_names=[_get_name(x) for x in share_files[:8] if _get_name(x)],
                        circuit_state=ai_circuit,
                    )
                    if target:
                        self._line(f"AI 兜底识别: {origin_name} → {target}")
                if not target:
                    self._line(f"Guessit 未命中规范季集，保持原名: {origin_name}")
                return target or mr.sub(pattern, replace, origin_name)
            except Exception as exc:
                logger.debug("drama guessit/AI target skipped %s: %s", origin_name, exc)
                return mr.sub(pattern, replace, origin_name)
        return mr.sub(pattern, replace, origin_name)
