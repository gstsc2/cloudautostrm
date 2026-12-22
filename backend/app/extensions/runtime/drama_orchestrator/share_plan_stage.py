"""v3.2.0-r16: 追剧转存计划终排、伴生压缩包过滤与子目录分桶辅助 Mixin（保持全文件 <800L）。"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from app.extensions.runtime.drama_orchestrator.common import (
    _ARCHIVE_EXTS,
    DramaPlanItem,
    _get_fid,
    _get_name,
    _has_file_extension,
    _is_archive_name,
    _is_dir,
    _is_video_name,
    _normalize_name,
)
from app.extensions.runtime.magic_rename import MagicRename
from app.services.media_parser import extract_existing_dest_episodes

logger = logging.getLogger(__name__)


class DramaSharePlanStageMixin:
    def _task_media_exts(self) -> set[str]:
        media_exts = {
            ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
            ".rmvb", ".rm", ".webm", ".mpg", ".mpeg", ".iso", ".m4v", ".strm",
        }
        if self._allow_archives_for_task():
            media_exts = media_exts | _ARCHIVE_EXTS
        return media_exts

    def _share_dir_has_eligible_media(
        self,
        *,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        file_pattern: re.Pattern[str] | None = None,
        subdir_pattern: re.Pattern[str] | None = None,
        _depth: int = 0,
        _visited: set[str] | None = None,
    ) -> bool:
        if _depth > 3:
            self._share_walk_skipped_dirs = True
            return False
        if not pdir_fid:
            return False
        visited = _visited if _visited is not None else set()
        if pdir_fid in visited:
            return False
        visited.add(pdir_fid)
        items = self._fetch_share_items(pwd_id=pwd_id, stoken=stoken, pdir_fid=pdir_fid)
        if not items:
            return False
        from app.services.library_episode_dedup import is_transfer_junk

        allow_archives = self._allow_archives_for_task()
        media_exts = self._task_media_exts()
        selected_fids = self._selected_fid_set()
        task_exclude_kws = self._task_exclude_keywords()
        match_exclude_keyword = None
        if selected_fids is None and task_exclude_kws:
            from app.services.monitor_organize.episode_seq import match_exclude_keyword as _match_exclude_keyword

            match_exclude_keyword = _match_exclude_keyword
        subdirs: list[str] = []
        for raw in items:
            name = _get_name(raw)
            fid = _get_fid(raw)
            if not name or not fid:
                continue
            if _is_dir(raw):
                if subdir_pattern is None or subdir_pattern.search(name):
                    subdirs.append(fid)
                else:
                    self._share_walk_skipped_dirs = True
                continue
            if file_pattern and not file_pattern.search(name):
                continue
            if is_transfer_junk(name, allow_archives=allow_archives, file_size=raw.get("size")):
                continue
            if os.path.splitext(name)[1].lower() not in media_exts:
                continue
            if match_exclude_keyword is not None and match_exclude_keyword(name, task_exclude_kws):
                continue
            return True
        for sub_fid in subdirs:
            if self._share_dir_has_eligible_media(
                pwd_id=pwd_id,
                stoken=stoken,
                pdir_fid=sub_fid,
                file_pattern=file_pattern,
                subdir_pattern=subdir_pattern,
                _depth=_depth + 1,
                _visited=visited,
            ):
                return True
        return False

    def _filter_covered_companion_archives(
        self,
        items: list[dict[str, Any]],
        *,
        name_key: str,
        path_fn: Any,
        log_prefix: str = "",
        task_tmdb_title: str = "",
        media_type: str = "",
    ) -> list[dict[str, Any]]:
        from app.services.library_episode_dedup import (
            collect_planned_video_archive_guard,
            is_archive_covered_by_planned_videos,
        )

        video_pairs = [
            (str(it.get(name_key) or ""), str(path_fn(it)))
            for it in items
            if _is_video_name(str(it.get(name_key) or ""))
        ]
        if not video_pairs or not any(_is_archive_name(str(it.get(name_key) or "")) for it in items):
            return items
        planned_keys, planned_stems = collect_planned_video_archive_guard(
            video_pairs, task_tmdb_title=task_tmdb_title, media_type=media_type,
        )
        kept: list[dict[str, Any]] = []
        for it in items:
            cname = str(it.get(name_key) or "")
            if _is_archive_name(cname) and is_archive_covered_by_planned_videos(
                cname,
                planned_keys=planned_keys,
                planned_stems=planned_stems,
                full_path=str(path_fn(it)),
                task_tmdb_title=task_tmdb_title,
                media_type=media_type,
            ):
                label = f"{log_prefix}/{cname}" if log_prefix else cname
                self._line(f"跳过: 同分享已包含对应视频文件，跳过重复压缩包 {label}")
                continue
            kept.append(it)
        return kept

    def _plan_transfer_finalize_plan(
        self,
        *,
        candidates: list[dict[str, Any]],
        dest_file_list: list[dict[str, Any]],
        mr: MagicRename,
        taskname: str,
        replace: str,
        ignore_extension: bool,
        start_index: int,
        selected_fids: set[str] | None,
        to_ts: Any,
    ) -> list[DramaPlanItem]:
        if selected_fids is None and self.quality_policy is not None and self.quality_policy.enabled and candidates:
            candidates = self._select_best_quality_entries(
                candidates,
                label_fn=lambda item: str(item.get("file_name") or ""),
            )
            committed_candidates: list[dict[str, Any]] = []
            flat_parent_hint = str(getattr(self, "_share_title", "") or "").replace("\\", "/").replace("/", " ").strip()
            for item in candidates:
                if self._commit_quality_decision(
                    item.get("q_decision"),
                    origin_name=str(item.get("file_name") or ""),
                    file_size=item.get("size"),
                    context_label=str(item.get("file_name") or ""),
                    parent_path=flat_parent_hint,
                    context_hint=taskname,
                ):
                    committed_candidates.append(item)
            candidates = committed_candidates

        if selected_fids is None and self._allow_archives_for_task() and candidates:
            candidates = self._filter_covered_companion_archives(
                candidates,
                name_key="file_name",
                path_fn=lambda c: str(c.get("file_name") or ""),
                task_tmdb_title=str(self.task_data.get("tmdb_series_title") or taskname or ""),
                media_type=str(self.task_data.get("tmdb_media_type") or ""),
            )

        def _to_size(v):
            try:
                return int(v)
            except Exception as exc:
                logger.debug("解析文件大小失败 %r: %s", v, exc)
                return None

        # INV-68 (Issue #9): 撞目标名时按 (part, edition, content_variant) 语义消歧保活，防「第八期上/下」互吞
        from app.services.media_parser import parse_media_path as _parse_mp_sem

        def _semantic_tag(origin: str) -> tuple[tuple[str, str, str], str]:
            ir = _parse_mp_sem(origin, treat_as_path=False)
            p = str(ir.part or "").strip()
            ed = str(ir.edition or ir.edit_version or "").strip()
            cv = str(ir.content_variant or ir.variety_tag or "").strip()
            sig = (p.lower(), ed.lower(), cv.lower())
            tok = ".".join(dict.fromkeys(x for x in (p, ed, cv) if x))
            return sig, tok

        by_base_key: dict[str, list[int]] = {}
        for idx, f in enumerate(candidates):
            target = str(f.get("file_name_re") or "")
            if target:
                k = os.path.splitext(target)[0] if ignore_extension else target
                by_base_key.setdefault(k, []).append(idx)
        for idxs in by_base_key.values():
            if len(idxs) <= 1:
                continue
            sems = [_semantic_tag(str(candidates[i].get("file_name") or "")) for i in idxs]
            if len({s[0] for s in sems}) > 1:
                for i, (_sig, tok) in zip(idxs, sems):
                    if tok:
                        t_cur = str(candidates[i].get("file_name_re") or "")
                        stem_t, ext_t = os.path.splitext(t_cur)
                        if tok.lower() not in stem_t.lower():
                            new_t = f"{stem_t}.{tok}{ext_t}"
                            candidates[i]["file_name_re"] = new_t
                            self._line(f"撞名语义消歧保活: {candidates[i].get('file_name')} → {new_t}")

        best: dict[str, tuple[tuple[float, float], int]] = {}
        for idx, f in enumerate(candidates):
            target = str(f.get("file_name_re") or "")
            if not target:
                continue
            key = os.path.splitext(target)[0] if ignore_extension else target
            sz = _to_size(f.get("size"))
            ts = to_ts(f.get("updated_at"))
            score = (float(sz) if sz is not None else float("-inf"), ts if ts is not None else float("-inf"))
            prev = best.get(key)
            if prev is None or score > prev[0] or (score == prev[0] and idx > prev[1]):
                best[key] = (score, idx)
        keep_idx = set(v[1] for v in best.values())
        candidates = [f for idx, f in enumerate(candidates) if idx in keep_idx]

        if re.search(r"\{I+\}", replace or ""):
            dest_for_index = [{"file_name": _get_name(raw), "dir": _is_dir(raw)} for raw in dest_file_list if _get_name(raw)]
            mr.set_dir_file_list(dest_for_index, replace, start_index=start_index)
            mr.sort_file_list(candidates, start_index=start_index)

        plan: list[DramaPlanItem] = []
        for f in candidates:
            if self.coexist:
                dest = self.destinations.folder(f["target_season_dir"])
                if dest.contains_version(f["file_name"], f["file_name_re"]):
                    continue
                dest.reserve_version(f["file_name_re"], f["file_name"])
            plan.append(
                DramaPlanItem(
                    fid=str(f["fid"]),
                    fid_token=(str(f.get("fid_token")) if f.get("fid_token") is not None else None),
                    origin_name=str(f["file_name"]),
                    target_name=str(f["file_name_re"]),
                    target_season_dir=f.get("target_season_dir", ""),
                    ep_key=f.get("ep_key"),
                    quality_fallback=bool(f.get("quality_fallback") or False),
                    replace_target=f.get("replace_target"),
                    quality_label=str(f.get("quality_label") or ""),
                    file_size=max(0, int(_to_size(f.get("size")) or 0)),
                    fingerprints=f.get("fingerprints"),
                )
            )
        return plan

    def _skip_subdir_file(
        self, *, name, target_name, raw, dest_file_names, ignore_extension, existing_metas,
        sub_full_path, share_dir_name, effective_share_parent, rename_cfg, bypass_library_dedup, destination,
    ) -> bool:
        if self.coexist:
            if destination.contains_version(name, target_name):
                self._line(f"跳过: 目标目录已存在相同版本 {target_name}")
                return True
            return self._check_library_episode_dedup(
                name, target_name, file_size=raw.get("size"), full_path=sub_full_path,
            )[0]
        relative = destination.relative if destination else ""
        if existing_metas:
            if _normalize_name(name, ignore_extension) in dest_file_names:
                return True
            if self._is_history_transferred(origin_name=name, target_name="", relative_dir=relative):
                self._line(f"跳过: 历史已转存 origin={name}")
                return True
            skip_after, after_reason = self._check_library_episode_dedup(
                name, target_name, file_size=raw.get("size"), only_after_only=True, full_path=sub_full_path,
            )
            if skip_after:
                self._line(f"跳过: {after_reason} file={share_dir_name}/{name}")
                return True
        else:
            if (
                _normalize_name(name, ignore_extension) in dest_file_names
                or _normalize_name(target_name, ignore_extension) in dest_file_names
            ):
                return True
            if not bypass_library_dedup:
                if self._is_history_transferred(origin_name=name, target_name=target_name, relative_dir=relative):
                    self._line(f"跳过: 历史已转存 origin={name} target={target_name}")
                    return True
                skip_ep, skip_ep_reason = self._check_library_episode_dedup(
                    name, target_name, file_size=raw.get("size"), full_path=sub_full_path,
                )
                if skip_ep:
                    self._line(f"跳过: {skip_ep_reason} file={share_dir_name}/{name}")
                    return True
                if _is_video_name(name) and dest_file_names:
                    from app.services.drama_episode_slot import find_dest_slot_collision

                    hit_dest, hit_slot = find_dest_slot_collision(
                        name,
                        target_name,
                        dest_file_list=destination.items if destination else list(dest_file_names),
                        parent_dir=effective_share_parent or share_dir_name,
                        full_path=sub_full_path,
                        task_tmdb_title=str(rename_cfg.get("tmdb_series_title") or self.task_data.get("taskname") or ""),
                        media_type=str(rename_cfg.get("tmdb_media_type") or ""),
                        allow_hdr_variants_coexist=bool(self.task_data.get("allow_hdr_variants_coexist", False)),
                    )
                    if hit_dest is not None:
                        self._line(f"跳过: 目标目录已存在同集（异名/跨格式命中 {hit_slot.ep_key or hit_dest.get('file_name', '')}） file={share_dir_name}/{name}")
                        return True
        return False

    def _sync_share_dir_stage_items(
        self,
        *,
        sorted_items: list[dict[str, Any]],
        share_dir_name: str,
        effective_share_parent: str,
        share_ctx_hint: str,
        dest_file_names: set[str],
        ignore_extension: bool,
        allow_archives: bool,
        file_pattern: re.Pattern[str] | None,
        rename_cfg: dict[str, Any],
        sibling_video_names: list[str],
        subdir_summary: Any,
        bypass_library_dedup: bool,
        dest_relative_path: str = "",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        from app.services.library_episode_dedup import is_transfer_junk

        dir_raws: list[dict[str, Any]] = []
        staged_files: list[dict[str, Any]] = []
        selected_fids = self._selected_fid_set()
        task_exclude_kws = self._task_exclude_keywords()

        for raw in sorted_items:
            name = _get_name(raw)
            fid = _get_fid(raw)
            if not name or not fid:
                continue
            if _is_dir(raw):
                dir_raws.append(raw)
                continue
            if self.task_data.get("_cross_drive_trial") and not _is_video_name(name):
                continue
            if file_pattern and not file_pattern.search(name):
                self._line(f"跳过: 未命中过滤规则 {share_dir_name}/{name}")
                continue
            if is_transfer_junk(name, allow_archives=allow_archives, file_size=raw.get("size")):
                self._line(f"跳过: 过滤非媒体/归档/引流广告文件 {share_dir_name}/{name}")
                continue
            if not _has_file_extension(name):
                self._line(f"跳过: 无扩展名文件 {name}")
                continue
            is_video_or_archive = _is_video_name(name) or (allow_archives and _is_archive_name(name))
            if selected_fids is None and task_exclude_kws:
                from app.services.monitor_organize.episode_seq import match_exclude_keyword

                hit_ex_kw = match_exclude_keyword(name, task_exclude_kws)
                if hit_ex_kw:
                    self._line(f"跳过: 命中任务排除关键词「{hit_ex_kw}」 {share_dir_name}/{name}")
                    continue
            if (
                rename_cfg["variety_extra_policy"] == "exclude"
                and not rename_cfg["conv_pattern"].strip()
                and is_video_or_archive
            ):
                from app.extensions.runtime.guessit_fallback import check_variety_extra_excluded

                ex_hit, ex_kw = check_variety_extra_excluded(
                    name,
                    variety_extra_policy=rename_cfg["variety_extra_policy"],
                    variety_extra_keywords=rename_cfg["variety_extra_keywords"],
                )
                if ex_hit:
                    self._line(f"跳过: 已按同步综艺加更排除策略跳过（命中 {ex_kw}） {share_dir_name}/{name}")
                    continue
            if (
                selected_fids is None
                and _is_video_name(name)
                and self._should_skip_tmdb_season_unmatched(
                    name,
                    parent_dir=str(share_dir_name or self.task_data.get("taskname") or ""),
                    variety_episode_mode=rename_cfg.get("variety_episode_mode"),
                    tmdb_media_type=rename_cfg.get("tmdb_media_type"),
                    tv_seasons_full=rename_cfg.get("tmdb_tv_seasons_full"),
                    tmdb_title=str(rename_cfg.get("tmdb_series_title") or ""),
                )
            ):
                self._line(f"跳过: TMDB 全季未匹配到任何候选剧集（已开启跳过未匹配） {share_dir_name}/{name}")
                continue
            existing_episodes = None
            if is_video_or_archive and rename_cfg["can_tmdb_rename"]:
                if self.destinations.auto or self.coexist:
                    existing_episodes = self.destinations.resolve(name, name, dest_relative_path).episode_pairs()
                else:
                    existing_episodes = extract_existing_dest_episodes(dest_file_names)
            target_name = (
                self._resolve_subdir_target_name(
                    name, cfg=rename_cfg, sibling_names=sibling_video_names, parent_dir=effective_share_parent,
                    dir_summary=subdir_summary, existing_dest_episodes=existing_episodes,
                )
                if is_video_or_archive else name
            )
            destination = None
            if self.destinations.auto or self.coexist:
                destination = self.destinations.resolve(target_name, name, dest_relative_path)
                target_name = self.destinations.target_name(target_name)
                if not self.coexist:
                    dest_file_names = {_normalize_name(n, ignore_extension) for n in destination.names}
            sub_full_path = f"{effective_share_parent}/{name}" if effective_share_parent else f"{share_dir_name}/{name}"
            from app.services.drama_cross_progress import already_covered

            if selected_fids is None and already_covered(
                self.task_data.get("_cross_drive_pairs"), target_name, name, effective_share_parent,
            ):
                continue
            existing_metas = (
                []
                if bypass_library_dedup
                else self._lookup_library_existing_metas(
                    name,
                    target_name=target_name,
                    parent_dir=effective_share_parent or share_dir_name,
                    full_path=sub_full_path,
                    dest_file_list=destination.items if destination else None,
                    dest_relative_path=destination.relative if destination else dest_relative_path,
                )
            )
            if self._skip_subdir_file(
                name=name, target_name=target_name, raw=raw, dest_file_names=dest_file_names,
                ignore_extension=ignore_extension, existing_metas=existing_metas, sub_full_path=sub_full_path,
                share_dir_name=share_dir_name, effective_share_parent=effective_share_parent, rename_cfg=rename_cfg,
                bypass_library_dedup=bypass_library_dedup, destination=destination,
            ):
                continue
            q_decision = self._precheck_quality_gate(
                origin_name=name,
                file_size=raw.get("size"),
                context_label=f"{share_dir_name}/{name}",
                existing_metas=existing_metas or None,
                parent_path=effective_share_parent,
                context_hint=share_ctx_hint, destination=destination,
            )
            if q_decision is not None and q_decision.action in (
                "skip_cam_blocked", "skip_oversize", "skip_dv_excluded",
                "skip_already_saved_ep", "skip_existing", "skip_existing_quality_ok",
            ):
                continue
            staged_files.append({"raw": raw, "name": name, "fid": fid, "target_name": target_name,
                                 "q_decision": q_decision, "destination": destination})

        if selected_fids is None and allow_archives and staged_files:
            staged_files = self._filter_covered_companion_archives(
                staged_files,
                name_key="name",
                path_fn=lambda it: (
                    f"{effective_share_parent}/{it['name']}"
                    if effective_share_parent
                    else f"{share_dir_name}/{it['name']}"
                ),
                log_prefix=share_dir_name,
                task_tmdb_title=str(rename_cfg.get("tmdb_series_title") or self.task_data.get("taskname") or ""),
                media_type=str(rename_cfg.get("tmdb_media_type") or ""),
            )
        return dir_raws, staged_files
