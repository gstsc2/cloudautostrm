"""Read-only share traversal, per-directory destination lookup and filename resolution."""

from __future__ import annotations

import logging
import os
import posixpath
import re
from typing import Any

from app.core.errors import bad_request
from app.core.net_safety import safe_compile_regex
from app.extensions.runtime.drama_orchestrator.destinations import DramaDestinations
from app.extensions.runtime.drama_orchestrator.season_subdir import auto_season_enabled
from app.extensions.runtime.magic_rename import MagicRename
from app.services.library_episode_dedup import is_transfer_junk
from app.services.monitor_organize import episode_groups
from app.services.media_parser.types import VIDEO_EXTS as _MP_VIDEO_EXTS

logger = logging.getLogger(__name__)

_VIDEO_EXTS = _MP_VIDEO_EXTS | frozenset({".strm"})


def _is_dir(item: dict[str, Any]) -> bool:
    if item.get("dir") is not None:
        return bool(item.get("dir"))
    if item.get("is_dir") is not None:
        return bool(item.get("is_dir"))
    if item.get("isdir") is not None:
        return str(item.get("isdir")) in ("1", "true", "True")
    from app.extensions.runtime.drama_orchestrator.common import is_dir

    return is_dir(item)


def _get_name(item: dict[str, Any]) -> str:
    return str(
        item.get("file_name")
        or item.get("server_filename")
        or item.get("fileName")
        or item.get("name")
        or ""
    ).strip()


def _get_fid(item: dict[str, Any]) -> str:
    from app.extensions.runtime.drama_orchestrator.common import get_fid

    return get_fid(item).strip()


def _get_size(item: dict[str, Any]) -> int:
    try:
        return max(0, int(item.get("size") or 0))
    except (TypeError, ValueError) as _exc:
        logger.debug("handled exception at services/task_transfer_plan.py:128: %s", _exc)
        return 0


def _collect_share_files_readonly(
    adapter: Any,
    pwd_id: str,
    stoken: str,
    pdir_fid: str,
    *,
    max_depth: int = 4,
    depth: int = 0,
    prefix: str = "",
    risk_counter: list[int] | None = None,
    traversal: dict | None = None,
) -> list[dict[str, Any]]:
    detail = adapter.get_detail(pwd_id, stoken, pdir_fid) or {}
    if isinstance(detail, dict):
        detail_code = detail.get("code")
        if detail_code is not None and str(detail_code).strip() not in ("0", "200", ""):
            err_msg = str(detail.get("message") or detail.get("msg") or detail.get("error") or f"code={detail_code}").strip()
            raise bad_request("TASK_SHARE_TOKEN_FAILED", f"读取源分享文件列表失败：{err_msg}")
    detail_data = detail.get("data") if isinstance(detail, dict) else None
    if isinstance(detail_data, dict) and risk_counter is not None:
        rc = int(detail_data.get("risk_file_count") or 0)
        if rc > 0:
            risk_counter[0] += rc
    raw_items = ((detail.get("data") or {}).get("list")) or []
    files: list[dict[str, Any]] = []
    dirs: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        if _is_dir(raw):
            dirs.append(raw)
        else:
            name = _get_name(raw)
            if name:
                files.append(
                    {
                        "fid": _get_fid(raw),
                        "name": name,
                        "rel_path": posixpath.join(prefix, name) if prefix else name,
                        "size": _get_size(raw),
                    }
                )
    if traversal is not None and dirs:
        subdir_pattern = traversal.get("pattern")
        if subdir_pattern:
            dirs = [row for row in dirs if subdir_pattern.search(_get_name(row))]
        elif depth == 0:
            from app.services.media_parser.normalizers import should_unwrap_single_wrapper_dir

            has_media = any(os.path.splitext(f["name"])[1].lower() in traversal["media_exts"] for f in files)
            if has_media:
                dirs = []
            elif len(dirs) == 1 and should_unwrap_single_wrapper_dir(_get_name(dirs[0]), savepath=traversal["savepath"]):
                traversal["unwrap"] = _get_name(dirs[0])
    if depth < max_depth and dirs:
        for d in dirs[:50]:
            dfid = _get_fid(d)
            dname = _get_name(d)
            if not dfid:
                continue
            sub_prefix = posixpath.join(prefix, dname) if prefix else dname
            files.extend(
                _collect_share_files_readonly(
                    adapter,
                    pwd_id,
                    stoken,
                    dfid,
                    max_depth=max_depth,
                    depth=depth + 1,
                    prefix=sub_prefix,
                    risk_counter=risk_counter, traversal=traversal,
                )
            )
    return files


class TransferPlanInputsMixin:
    def _read_destinations(self, task, override):
        if override is not None:
            # Test/offline overrides can include paths relative to the configured savepath.
            folders = {"": []}
            for value in override:
                parts = value.strip("/").split("/") if self.traversal is not None else [value]
                parent = ""
                for name in parts[:-1]:
                    child = posixpath.join(parent, name)
                    if child not in folders:
                        folders[parent].append({"file_name": name, "fid": child, "is_dir": True})
                        folders[child] = []
                    parent = child
                folders[parent].append({"file_name": parts[-1]})
            return DramaDestinations(self.destination_data, folders[""], lambda fid: {"data": {"list": folders[fid]}})

        def list_dir(fid):
            listing = self.adapter.ls_dir(fid) or {}
            data = listing.get("data") or {}
            self.risk_counter[0] += max(0, int(data.get("risk_file_count") or 0))
            return listing

        root = []
        savepath = task.savepath.strip()
        if savepath and hasattr(self.adapter, "get_fids"):
            try:
                found = self.adapter.get_fids([savepath]) or []
                fid = _get_fid(found[0]) if found and isinstance(found[0], dict) else ""
                if fid and hasattr(self.adapter, "ls_dir"):
                    rows = (list_dir(fid).get("data") or {}).get("list") or []
                    root = [row for row in rows if isinstance(row, dict)]
            except Exception as exc:
                logger.debug("plan-transfer 查询目标目录现存文件跳过 savepath=%s err=%s", savepath, exc)
        return DramaDestinations(self.destination_data, root, list_dir)

    def _list_files(self, task, dest_file_names_override):
        if self.mgr is not None:
            self.mgr.init_for_tasks([self.task_spec])
            self.adapter = self.mgr.get_adapter_for_task(self.task_spec)
            if self.adapter is None:
                self.adapter = self.mgr.get_adapter_for_task(self.task_spec, allow_inactive=True)
            if self.adapter is not None and not getattr(self.adapter, "is_active", False):
                self.adapter.init()
            if self.adapter is None or not getattr(self.adapter, "is_active", True):
                init_err = getattr(self.adapter, "last_init_error", None) or self.mgr.get_last_init_error(self.task_spec)
                detail_msg = f"未找到可用的网盘账号（{init_err}）" if init_err else "未找到可用的网盘账号，请检查账号状态"
                raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", detail_msg)
            self.resolved_account_name = str(getattr(self.adapter, "account_name", None) or self.account_name or self.drive_type)

        pwd_id, passcode, pdir_fid, _ = self.adapter.extract_url(self.shareurl)
        if not pwd_id:
            raise bad_request("TASK_SHAREURL_INVALID", "无法解析该分享链接的 pwd_id")
        token_resp = self.adapter.get_stoken(pwd_id, passcode or "") or {}
        stoken = ((token_resp.get("data") or {}).get("stoken")) or ""
        if not stoken:
            raise bad_request("TASK_SHARE_TOKEN_FAILED", str(token_resp.get("message") or "获取分享凭证失败，链接可能已失效"))
        share_title_hint = str(((token_resp.get("data") or {}).get("title")) or "").strip()

        self.risk_counter = [0]
        self.traversal = None
        if self.coexist or auto_season_enabled(self.destination_data):
            from app.services.media_parser import ARCHIVE_EXTS

            pattern = task.update_subdir.strip()
            self.traversal = {
                "savepath": task.savepath,
                "pattern": safe_compile_regex(pattern, max_length=512) if pattern else None,
                "media_exts": _VIDEO_EXTS | (ARCHIVE_EXTS if self.allow_archives else set()),
            }
        self.share_files = _collect_share_files_readonly(
            self.adapter,
            pwd_id,
            str(stoken),
            "" if pdir_fid is None else str(pdir_fid),
            risk_counter=self.risk_counter, traversal=self.traversal,
        )

        self.destinations = self._read_destinations(task, dest_file_names_override)

        pattern = str(getattr(task, "pattern", "") or "")
        replace = str(getattr(task, "replace", "") or "")
        self.ignore_ext = bool(getattr(task, "ignore_extension", False))
        self.mr = MagicRename(magic_regex=self.magic_regex_map)
        self.mr.set_taskname(str(getattr(task, "taskname", "") or ""))
        self.pattern_conv, self.replace_conv = self.mr.magic_regex_conv(pattern, replace)
        try:
            self.compiled_pat = safe_compile_regex(self.pattern_conv, max_length=2048) if self.pattern_conv else None
        except (ValueError, re.error) as exc:
            logger.warning("任务预演跳过不安全或非法正则 pattern=%r err=%s", self.pattern_conv[:120], exc)
            self.compiled_pat = None
        self.filter_only = bool(self.pattern_conv.strip()) and not bool(self.replace_conv.strip())

        self.to_transfer: list[dict[str, Any]] = []
        self.waiting_items: list[dict[str, Any]] = []
        self.skipped_items: list[dict[str, Any]] = []
        self.quality_video_candidates: list[dict[str, Any]] = []
        self.skipped_library = 0
        self.skipped_dest = 0
        self.skipped_filter = 0
        self.skipped_junk = 0
        self.skipped_quality = 0
        self.upgrade_count = 0
        self.total_share_bytes = 0
        self.transfer_bytes = 0
        self.taskname_str = str(getattr(task, "taskname", "") or "")
        self.eff_media_type = self.task_media_type or ("movie" if self.effective_quality_policy.profile == "movie" else "tv")
        from app.services.monitor_organize.episode_seq import normalize_exclude_keywords

        self.task_exclude_kws = normalize_exclude_keywords(self.extra.get("exclude_keywords"))
        task_skip_unmatched = self.extra.get("tmdb_season_skip_unmatched") is True
        self.tp_tmdb_season_index: Any = None
        if task_skip_unmatched and self.mt_norm != "movie" and self.tmdb_tv_seasons_full:
            eff_v_mode = str(self.extra.get("variety_episode_mode") or "").strip().lower() or self.variety_mode_default
            if eff_v_mode == "tmdb_season":
                from app.services.monitor_organize.tmdb_season_matcher import TmdbEpisodeIndex

                _idx_tmp = TmdbEpisodeIndex(self.tmdb_tv_seasons_full, show_title=str(self.tmdb_series_title or ""))
                if _idx_tmp.all_episodes:
                    self.tp_tmdb_season_index = _idx_tmp

        self.clean_share_title_hint = str(share_title_hint or "").replace("\\", "/").replace("/", " ").strip()

    def _preview_target(self, name, parent, order, siblings, relative):
        from app.extensions.runtime.guessit_fallback import guessit_media_target
        from app.services.media_parser import summarize_directory_episodes

        cfg = self.db_ctx.get("rename_config") or {}
        if not self.tmdb_series_title or cfg.get("disabled"):
            return name
        seasons = order.seasons_full if order.group_id else self.destination_data["tmdb_tv_seasons"]
        full = order.seasons_full if order.group_id else self.tmdb_tv_seasons_full
        if parent not in self.dir_summaries:
            self.dir_summaries[parent] = summarize_directory_episodes(siblings, parent_dir=parent)
        return guessit_media_target(
            name, media_type=self.mt_norm, tmdb_title=self.tmdb_series_title, tmdb_id=self.task_tmdb_id,
            tmdb_year=self.db_ctx.get("tmdb_year"), tv_seasons=seasons, tv_seasons_full=full,
            tv_rename_template=cfg.get("tv_rename_template"), movie_rename_template=cfg.get("movie_rename_template"),
            variety_episode_mode=self.extra.get("variety_episode_mode") or self.variety_mode_default,
            variety_extra_policy=cfg.get("variety_extra_policy"), variety_extra_keywords=cfg.get("variety_extra_keywords"),
            global_identify_rules=self.db_ctx.get("global_words"), parent_dir=parent, sibling_names=siblings,
            dir_summary=self.dir_summaries[parent],
            existing_dest_episodes=self.destinations.resolve(name, name, relative).episode_pairs(),
            trace_tag="drama_preview",
        ) or name

    def _collect(self, now_utc, force_bypass_quality_wait):
        from app.services.monitor_organize.episode_seq import match_exclude_keyword

        self.dir_summaries = {}
        siblings = {}
        if self.traversal is not None:
            for f in self.share_files:
                if os.path.splitext(f["name"])[1].lower() in _VIDEO_EXTS:
                    siblings.setdefault(posixpath.dirname(f["rel_path"]), []).append(f["name"])
        for f in self.share_files:
            name = f["name"]
            rel_dir_only = posixpath.dirname(str(f.get("rel_path") or "")).strip("/")
            if self.clean_share_title_hint:
                if not rel_dir_only:
                    rel_dir_hint = self.clean_share_title_hint
                else:
                    first_seg = rel_dir_only.split("/", 1)[0].strip()
                    rel_dir_hint = (
                        rel_dir_only
                        if first_seg.lower() == self.clean_share_title_hint.lower()
                        else f"{self.clean_share_title_hint}/{rel_dir_only}"
                    )
            else:
                rel_dir_hint = rel_dir_only
            size = int(f["size"] or 0)
            self.total_share_bytes += size
            if self.compiled_pat and not self.compiled_pat.search(name):
                self.skipped_filter += 1
                self.skipped_items.append({"name": name, "size": size, "reason": "未命中筛选正则", "category": "filter", "action": "skip_filter"})
                continue
            if is_transfer_junk(name, allow_archives=self.allow_archives, file_size=size):
                self.skipped_junk += 1
                self.skipped_items.append({"name": name, "size": size, "reason": "过滤非媒体/归档/引流广告文件", "category": "junk", "action": "skip_junk"})
                continue
            if self.task_exclude_kws:
                hit_ex_kw = match_exclude_keyword(name, self.task_exclude_kws)
                if hit_ex_kw:
                    self.skipped_filter += 1
                    self.skipped_items.append(
                        {
                            "name": name,
                            "size": size,
                            "reason": f"命中任务排除关键词「{hit_ex_kw}」跳过",
                            "category": "filter",
                            "action": "skip_filter",
                        }
                    )
                    continue
            target_name = name if self.filter_only else (self.mr.sub(self.pattern_conv, self.replace_conv, name) if self.pattern_conv else name)
            ext = os.path.splitext(name)[1].lower()
            is_video = ext in _VIDEO_EXTS
            order = self.orders.for_path(f"{rel_dir_hint}/{name}") if is_video else episode_groups.EpisodeOrder()
            if self.traversal is not None:
                relative = rel_dir_only
                if self.traversal.get("unwrap") and not self.destinations.auto:
                    relative = relative.partition("/")[2]
                f["dest_relative_path"] = relative
                if not order.error and is_video and not self.pattern_conv and not self.replace_conv:
                    parent = rel_dir_hint or self.destination_data["savepath"] or self.taskname_str
                    try:
                        target_name = self._preview_target(name, parent, order, siblings.get(rel_dir_only, []), relative)
                    except (ValueError, TypeError, KeyError) as exc:
                        logger.debug("Preview rename failed for %s: %s", name, exc)
                        target_name = name
            if order.error or (order.mode != "aired" and not self.filter_only):
                try:
                    target_name = episode_groups.ordered_filename(order, name, target_name, rel_dir_hint)
                except episode_groups.EpisodeOrderUnavailable as exc:
                    self.order_failure = str(exc)
                    self.skipped_filter += 1
                    self.skipped_items.append({"name": name, "size": size, "reason": self.order_failure,
                                          "category": "episode_group", "action": "needs_confirm"})
                    continue
            slot_name = target_name if order.mode != "aired" else name
            if is_video and self.tp_tmdb_season_index is not None and order.mode == "aired":
                from app.services.monitor_organize.tmdb_season_matcher import match_file_to_tmdb_episode

                mres = match_file_to_tmdb_episode(self.tp_tmdb_season_index, name, parent_dir=self.taskname_str)
                if (not mres.matched) and (mres.season is None or mres.episode is None):
                    self.skipped_filter += 1
                    self.skipped_items.append(
                        {
                            "name": name,
                            "size": size,
                            "reason": "TMDB 全季未匹配到任何候选剧集（跳过）",
                            "category": "filter",
                            "action": "skip_filter",
                        }
                    )
                    continue

            self._consider(f, name, slot_name, target_name, size, is_video, rel_dir_hint, now_utc, force_bypass_quality_wait)
