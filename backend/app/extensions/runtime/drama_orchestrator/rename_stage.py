"""v2.66.0: 追剧转存后重命名执行、二次校验与重命名落地后历史记录回写。"""

from __future__ import annotations

import logging
from typing import Any

from app.extensions.runtime.magic_rename import MagicRename
from app.services.monitor_organize import episode_groups

from app.extensions.runtime.drama_orchestrator.common import (
    DramaPlanItem,
    _get_fid,
    _get_name,
    _is_dir,
    _validate_code_status,
)

logger = logging.getLogger(__name__)


class DramaRenameStageMixin:
    @property
    def task_data(self):
        return self._task_data

    @task_data.setter
    def task_data(self, data):
        self._task_data = data
        self._orders = None
        if data.get("tmdb_media_type") != "tv" or not data.get("tmdb_id"):
            return
        # The root planner belongs to a sibling mixin. Decorate this executor's
        # target resolver before candidate deduplication or any drive writes.
        self._orders = episode_groups.DramaOrders(
            data, config=episode_groups.runtime_task_order(data), words=data.get("global_identify_rules"),
            seasons=data.get("tmdb_tv_seasons_full") or data.get("tmdb_tv_seasons"),
        )
        if hasattr(self, "_resolve_root_file_target_name"):
            self._resolve_root_file_target_name = self._ordered_root_target

    def _ordered_root_target(self, **kwargs):
        from app.extensions.runtime.drama_orchestrator.share_plan import DramaSharePlanMixin
        from app.extensions.runtime.drama_orchestrator.common import _is_video_name

        name, parent = kwargs["origin_name"], kwargs["root_parent_ctx"]
        if not self._orders or not _is_video_name(name):
            return DramaSharePlanMixin._resolve_root_file_target_name(self, **kwargs)
        order = self._orders.for_path(f"{parent}/{name}")
        if order.error:
            raise episode_groups.EpisodeOrderUnavailable(order.error)
        if order.group_id:
            kwargs.update(tmdb_tv_seasons=order.seasons_full, tmdb_tv_seasons_full=order.seasons_full)
        target = DramaSharePlanMixin._resolve_root_file_target_name(self, **kwargs)
        if not target or kwargs["filter_only_mode"]:
            return target
        return episode_groups.ordered_filename(order, name, target, parent)


    def _handoff_rename(self) -> bool:
        # The monitor does not receive this task's version label. Materialize
        # the labelled target before handoff, keeping refresh/notify ownership.
        owner = self.task_data.get("_ingest_owner_account")
        actual = self.task_data.get("_runtime_account_name") or self.task_data.get("account_name")
        if owner and owner != actual:
            return False
        labelled = self.coexist and self.task_data.get("multi_version_label")
        return bool(self.task_data.get("_ingest_handoff_rename") and not labelled)

    def _rename_one(self, *, fid: str, origin: str, target: str) -> bool:
        fid = str(fid or "").strip()
        origin = str(origin or "")
        target = str(target or "")
        self._last_renamed_fid = fid
        if not fid or not origin or not target or origin == target:
            return True
        try:
            resp = self._retry(
                action="rename",
                fn=lambda: self.adapter.rename(fid, target),
                validate=lambda r: _validate_code_status("rename", r),
            )
            from app.services.monitor_organize.applier import _derive_renamed_fid
            from app.services.trash_verification import checked, result_fid
            receipt = checked(resp)
            renamed_fid = result_fid(receipt)
            if self.task_data.get("_cross_drive_trial") and renamed_fid in {"0", "-1"}:
                raise ValueError("无效的改名回执")
            if getattr(self.adapter, "DRIVE_TYPE", "") == "quark" and renamed_fid and renamed_fid != fid:
                raise ValueError("夸克改名回执与转存文件标识不一致")
            self._last_renamed_fid = renamed_fid or _derive_renamed_fid(fid, target, None)
            self._renamed_fids_map[fid] = self._last_renamed_fid
            return True
        except Exception as exc:
            self._line(f"FAIL: 重命名失败 {origin} → {target} err={str(exc).strip() or type(exc).__name__}")
            return False

    def _rename_by_fids(self, *, saved_fids: list[str], plan: list[DramaPlanItem], dest_root_fid: str) -> None:
        dest_root_fid = str(dest_root_fid or "").strip()
        attempted: list[tuple[str, DramaPlanItem]] = []
        failed: set[str] = set()

        limit = min(len(saved_fids), len(plan))
        for i in range(limit):
            fid = str(saved_fids[i] or "").strip()
            if not fid:
                continue
            origin = str(plan[i].origin_name or "")
            target = str(plan[i].target_name or "")
            if not origin or not target or origin == target:
                continue
            attempted.append((fid, plan[i]))
            self._line(f"重命名：{origin} → {target}")
            if not self._rename_one(fid=fid, origin=origin, target=target):
                failed.add(fid)

        if not attempted or not dest_root_fid:
            return

        def _snapshot_dest() -> dict[str, dict] | None:
            try:
                listing = self._ls_dir(dest_root_fid)
                items = (listing.get("data") or {}).get("list") or []
                return {_get_fid(raw).strip(): raw for raw in items if not _is_dir(raw)}
            except Exception as exc:
                self._line(f"INFO: 重命名校验失败，无法读取目标目录 err={str(exc).strip() or type(exc).__name__}")
                return None

        def _is_renamed(fid: str, item: DramaPlanItem, files: dict[str, dict]) -> bool:
            # 路径型标识只采用改名回执或由原路径推导的新路径，绝不按同名反查。
            mapped = self._renamed_fids_map.get(fid, fid)
            row = files.get(mapped)
            if row is None:
                if mapped != fid and fid in files:
                    self._verify_saved_size(files[fid], item.file_size)
                return False
            self._verify_saved_size(row, item.file_size)
            return _get_name(row) == item.target_name

        files = _snapshot_dest() or {}
        need_retry = [(fid, item) for fid, item in attempted if not _is_renamed(fid, item, files)]

        retry_success = 0
        retry_failed = 0
        if need_retry:
            self._line(f"二次校验：待重试 {len(need_retry)}/{len(attempted)}")
            for fid, item in need_retry:
                self._line(f"重试重命名：{item.origin_name} → {item.target_name}")
                if self._rename_one(fid=fid, origin=item.origin_name, target=item.target_name):
                    failed.discard(fid)
                    retry_success += 1
                else:
                    retry_failed += 1

        final_ok = 0
        final_failed = 0
        files = _snapshot_dest()
        if files is not None:
            for fid, item in attempted:
                if _is_renamed(fid, item, files):
                    self._renamed_fids_map.setdefault(fid, fid)
                    final_ok += 1
                else:
                    if self.task_data.get("_cross_drive_trial"):
                        raise RuntimeError("跨盘试存未确认改名结果")
                    self._renamed_fids_map.pop(fid, None)
                    if fid in files:
                        self._verify_saved_size(files[fid], item.file_size)
                    final_failed += 1
        else:
            if self.task_data.get("_cross_drive_trial"):
                raise RuntimeError("跨盘试存未确认改名结果")
            final_ok = len(attempted) - len(failed)
            final_failed = len(failed)

        self._line(
            f"重命名摘要: total={len(attempted)} ok={final_ok} failed={final_failed} retry_ok={retry_success} retry_failed={retry_failed}"
        )

    def _build_subdir_rename_config(self) -> dict[str, Any]:
        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(str(self.task_data.get("taskname") or ""))
        conv_pattern, conv_replace = mr.magic_regex_conv(
            str(self.task_data.get("pattern") or ""),
            str(self.task_data.get("replace") or ""),
        )
        filter_only_mode = bool(conv_pattern.strip()) and not bool(conv_replace.strip())
        disable_guessit_fallback = bool(self.task_data.get("disable_guessit_tmdb_fallback_rename") or False)
        tmdb_series_title = str(self.task_data.get("tmdb_series_title") or "").strip() or None
        raw_year = self.task_data.get("tmdb_year")
        tmdb_year = int(raw_year) if isinstance(raw_year, int) else None
        return {
            "conv_pattern": conv_pattern,
            "conv_replace": conv_replace,
            "renamer": mr,
            "can_tmdb_rename": (
                (not filter_only_mode)
                and (not disable_guessit_fallback)
                and (not conv_pattern.strip())
                and (not conv_replace.strip())
                and bool(tmdb_series_title)
            ),
            "tmdb_series_title": tmdb_series_title,
            "tmdb_media_type": str(self.task_data.get("tmdb_media_type") or "").strip().lower(),
            "tmdb_year": tmdb_year,
            "tmdb_tv_seasons": self.task_data.get("tmdb_tv_seasons") if isinstance(self.task_data.get("tmdb_tv_seasons"), list) else None,
            "tmdb_tv_seasons_full": (
                self.task_data.get("tmdb_tv_seasons_full")
                if isinstance(self.task_data.get("tmdb_tv_seasons_full"), list)
                else None
            ),
            "tv_tpl": str(self.task_data.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
            "movie_tpl": str(self.task_data.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
            "variety_episode_mode": str(self.task_data.get("variety_episode_mode") or "").strip() or None,
            "variety_extra_policy": str(self.task_data.get("variety_extra_policy") or "").strip().lower(),
            "variety_extra_keywords": (
                self.task_data.get("variety_extra_keywords")
                if isinstance(self.task_data.get("variety_extra_keywords"), (list, tuple))
                else None
            ),
            "global_identify_rules": (
                self.task_data.get("global_identify_rules")
                if isinstance(self.task_data.get("global_identify_rules"), list)
                else None
            ),
            "ai_fallback_enabled": bool((self.task_data.get("extra") or {}).get("ai_fallback_enabled")),
        }

    def _resolve_subdir_target_name(self, origin_name: str, *, cfg: dict[str, Any], sibling_names: list[str], parent_dir: str = "", dir_summary: DirEpisodeSummary | None = None, existing_dest_episodes: frozenset[tuple[int, int]] | None = None) -> str:
        order = self._orders.for_path(f"{parent_dir}/{origin_name}") if self._orders else episode_groups.EpisodeOrder()
        if order.error:
            raise episode_groups.EpisodeOrderUnavailable(order.error)
        if order.group_id:
            cfg = dict(cfg, tmdb_tv_seasons=order.seasons_full, tmdb_tv_seasons_full=order.seasons_full)
        if not cfg.get("can_tmdb_rename"):
            if self.destinations and (self.destinations.auto or self.coexist) and cfg.get("conv_pattern") and cfg.get("conv_replace"):
                target = cfg["renamer"].sub(cfg["conv_pattern"], cfg["conv_replace"], origin_name)
                return episode_groups.ordered_filename(order, origin_name, target, parent_dir)
            return origin_name
        try:
            from app.extensions.runtime.guessit_fallback import guessit_media_target, resolve_drama_ai_fallback_target

            target = guessit_media_target(
                origin_name, media_type=cfg["tmdb_media_type"], tmdb_title=cfg["tmdb_series_title"], tmdb_year=cfg["tmdb_year"],
                tmdb_id=self.task_data.get("tmdb_id"),
                tv_seasons=cfg["tmdb_tv_seasons"], tv_seasons_full=cfg["tmdb_tv_seasons_full"],
                tv_rename_template=cfg["tv_tpl"], movie_rename_template=cfg["movie_tpl"],
                variety_episode_mode=cfg["variety_episode_mode"], variety_extra_policy=cfg["variety_extra_policy"] or None,
                variety_extra_keywords=cfg["variety_extra_keywords"], global_identify_rules=cfg["global_identify_rules"],
                trace_tag="drama_subdir", parent_dir=parent_dir, sibling_names=sibling_names, dir_summary=dir_summary, existing_dest_episodes=existing_dest_episodes,
            )
            if not target and cfg.get("ai_fallback_enabled"):
                ai_circuit = self.task_data.setdefault("_drama_ai_circuit", {"failures": 0})
                target = resolve_drama_ai_fallback_target(
                    origin_name,
                    media_type=cfg["tmdb_media_type"],
                    tmdb_id=self.task_data.get("tmdb_id"),
                    tmdb_title=cfg["tmdb_series_title"],
                    tmdb_year=cfg["tmdb_year"],
                    parent_dir=parent_dir or str(self.task_data.get("taskname") or ""),
                    tv_rename_template=cfg["tv_tpl"],
                    movie_rename_template=cfg["movie_tpl"],
                    sibling_names=sibling_names[:8],
                    circuit_state=ai_circuit,
                )
                if target:
                    self._line(f"AI 兜底识别: {origin_name} → {target}")
        except Exception as exc:
            logger.debug("drama subdir guessit/AI target skipped %s: %s", origin_name, exc)
            target = origin_name
        return episode_groups.ordered_filename(order, origin_name, target or origin_name, parent_dir)
