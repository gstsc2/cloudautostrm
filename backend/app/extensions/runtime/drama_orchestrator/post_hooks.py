"""v2.66.0: 追剧画质门禁、洗版安全删旧、库判重与后置 StorageMutationEvent 钩子。"""

from __future__ import annotations

from functools import partial
import logging
import posixpath
from typing import Any

from app.extensions.runtime.drama_orchestrator.common import _is_video_name
from app.extensions.runtime.drama_orchestrator.post_hooks_upgrade import DramaPostHooksUpgradeMixin, require_wash_ready
from app.extensions.runtime.drama_orchestrator.season_subdir import (
    auto_season_enabled, resolve_season_subdir, season_dir_number, season_quality_key,
)

logger = logging.getLogger(__name__)


class DramaPostHooksMixin(DramaPostHooksUpgradeMixin):
    @staticmethod
    def _coerce_quality_file_size(file_size: Any) -> int | None:
        if file_size is None or isinstance(file_size, bool):
            return None
        try:
            return int(file_size)
        except (TypeError, ValueError) as exc:
            logger.debug("coerce_quality_file_size invalid value=%r: %s", file_size, exc)
            return None

    def _is_upgrade_policy_active(self) -> bool:
        return bool(
            not self.coexist and self.quality_policy is not None
            and self.quality_policy.enabled
            and self.quality_policy.mode in ("upgrade", "wait_then_upgrade")
        )

    def _lookup_library_existing_metas(
        self,
        origin_name: str,
        *,
        target_name: str = "",
        parent_dir: str = "",
        full_path: str = "",
        dest_file_list: list[Any] | None = None,
        dest_relative_path: str = "",
    ) -> list[Any]:
        if not self._is_upgrade_policy_active() or not _is_video_name(origin_name):
            return []
        from app.services.drama_episode_slot import lookup_existing_metas_unified

        eff_mt = str(
            self.task_data.get("tmdb_media_type")
            or ("movie" if (self.quality_policy and self.quality_policy.profile == "movie") else "tv")
        ).strip().lower()
        task_title = str(self.task_data.get("tmdb_series_title") or self.task_data.get("taskname") or "")
        allow_hdr = bool(self.task_data.get("allow_hdr_variants_coexist", False))
        hits = lookup_existing_metas_unified(
            self.library_existing_episodes_detailed,
            origin_name=origin_name,
            target_name=target_name,
            parent_dir=parent_dir,
            full_path=full_path,
            task_tmdb_title=task_title,
            media_type=eff_mt,
            allow_hdr_variants_coexist=allow_hdr,
        )
        if hits:
            return hits
        if not dest_file_list:
            return []
        from .destinations import destination_upgrade_metas

        dest_dir, _ = self._compose_saved_full_path(dest_relative_path=dest_relative_path, file_name="")
        return destination_upgrade_metas(
            origin_name, target_name, dest_items=dest_file_list, dest_dir=dest_dir,
            parent_dir=parent_dir, full_path=full_path, task_title=task_title, media_type=eff_mt, allow_hdr=allow_hdr,
            account_id=self.task_data.get("_runtime_account_id") or getattr(self, "account_id", None),
            account_name=str(self.task_data.get("_runtime_account_name") or getattr(self, "account_name", None)
                             or self.task_data.get("account_name") or ""),
            drive_type=str(self.task_data.get("_runtime_drive_type") or getattr(self, "drive_type", None)
                           or getattr(self.adapter, "DRIVE_TYPE", None) or ""),
        )

    def _quality_parent(self, parent_path: str) -> str:
        return str(parent_path or getattr(self, "_share_title", "") or self.task_data.get("share_title")
                   or self.task_data.get("savepath") or "")

    def _precheck_quality_gate(
        self,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
        existing_metas: list[Any] | None = None,
        parent_path: str = "",
        context_hint: str = "",
        destination: Any = None,
    ) -> Any:
        """只读预判画质硬过滤（枪版/超体积/纯DV）、自动洗版四道护栏及本轮已转存同集跳过，不写 pending_episodes。"""
        if self.quality_policy is None or not self.quality_policy.enabled:
            return None
        if not _is_video_name(origin_name):
            return None
        from app.services.drama_quality_policy import QualityDecision, evaluate_episode_quality_decision

        size_int = self._coerce_quality_file_size(file_size)
        has_existing = bool(existing_metas)
        eff_ctx_hint = str(context_hint or self.task_data.get("taskname") or "")
        ep_key = None
        if destination and self.destinations.auto:
            ep_key = destination.quality_key(origin_name)
        elif auto_season_enabled(self.task_data):
            folder = resolve_season_subdir(
                self.task_data, "", origin_name, share_title=getattr(self, "_share_title", ""),
                parent_dir=parent_path or eff_ctx_hint,
            )
            season = season_dir_number(folder or self.task_data.get("savepath"), self.task_data.get("season_folder_template"))
            ep_key = season_quality_key(origin_name, season)
        decision = evaluate_episode_quality_decision(
            origin_name,
            file_size=size_int,
            policy=self.quality_policy,
            quality_state=self.quality_state,
            now_utc=self.quality_now_utc,
            existing_in_library=has_existing,
            ep_key=ep_key,
            existing_metas=existing_metas or None,
            manual_full_upgrade=self.manual_full_upgrade,
            force_bypass_quality_wait=bool(self.task_data.get("force_bypass_quality_wait")),
            media_type=self.task_data.get("tmdb_media_type"),
            taskname=str(self.task_data.get("taskname") or ""),
            parent_path=self._quality_parent(parent_path) or None,
            context_hint=eff_ctx_hint or None,
            mutate_state=False,
        )
        label = context_label or origin_name
        if decision.action in (
            "skip_cam_blocked",
            "skip_oversize",
            "skip_dv_excluded",
            "skip_existing",
            "skip_existing_quality_ok",
        ):
            self._line(f"跳过: {decision.reason} file={label}")
            return decision
        if not self.coexist and decision.ep_key in self.quality_saved_ep_keys:
            self._line(f"跳过: 本轮已转存同集版本（ep={decision.ep_key}） file={label}")
            return QualityDecision(
                action="skip_already_saved_ep",
                reason="本轮已转存同集版本",
                ep_key=decision.ep_key,
                quality=decision.quality,
            )
        return decision

    def _select_best_quality_entries(
        self,
        entries: list[dict[str, Any]],
        *,
        label_fn: Callable[[dict[str, Any]], str],
    ) -> list[dict[str, Any]]:
        """同批次存在多个非过滤候选命中同一 ep_key 时，按 (rank, prefer_hdr_bonus, file_size) 仅保留最高画质候选。"""
        if self.coexist or self.quality_policy is None or not self.quality_policy.enabled or len(entries) <= 1:
            return entries
        from app.services.drama_quality_policy import quality_candidate_sort_key

        best_idx_by_ep: dict[str, tuple[tuple[int, int, int], int, str]] = {}
        for idx, entry in enumerate(entries):
            dec = entry.get("q_decision")
            if dec is None:
                continue
            ek = str(dec.ep_key or "")
            if not ek:
                continue
            score = quality_candidate_sort_key(dec.quality, hdr_preference=self.quality_policy.hdr_preference)
            prev = best_idx_by_ep.get(ek)
            if prev is None or score > prev[0]:
                best_idx_by_ep[ek] = (score, idx, str(dec.quality.label))

        kept: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            dec = entry.get("q_decision")
            if dec is None or not str(dec.ep_key or ""):
                kept.append(entry)
                continue
            ek = str(dec.ep_key)
            _score, win_idx, win_label = best_idx_by_ep[ek]
            if idx == win_idx:
                kept.append(entry)
            else:
                self._line(f"跳过: 同集择优保留更高画质版本（{win_label}） file={label_fn(entry)}")
        return kept

    def _commit_quality_decision(
        self,
        decision: Any,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
        parent_path: str = "",
        context_hint: str = "",
    ) -> bool:
        """对择优后的单集候选提交等待态或放行（返回 True=继续转存，False=挂起/跳过）。"""
        if decision is None:
            return True
        label = context_label or origin_name
        if decision.action in (
            "skip_cam_blocked",
            "skip_oversize",
            "skip_dv_excluded",
            "skip_already_saved_ep",
            "skip_existing",
            "skip_existing_quality_ok",
        ):
            return False
        if not self.coexist and decision.ep_key in self.quality_saved_ep_keys:
            self._line(f"跳过: 本轮已转存同集版本（ep={decision.ep_key}） file={label}")
            return False
        if decision.action == "upgrade_replace":
            self._line(f"画质洗版放行: {decision.reason} file={label}")
            return True
        if decision.action == "wait_higher_quality":
            from app.services.drama_quality_policy import evaluate_episode_quality_decision

            size_int = self._coerce_quality_file_size(file_size)
            eff_ctx_hint = str(context_hint or self.task_data.get("taskname") or "")
            evaluate_episode_quality_decision(
                origin_name,
                file_size=size_int,
                policy=self.quality_policy,  # type: ignore[arg-type]
                quality_state=self.quality_state,
                now_utc=self.quality_now_utc,
                existing_in_library=False,
                force_bypass_quality_wait=False,
                ep_key=decision.ep_key,
                media_type=self.task_data.get("tmdb_media_type"),
                taskname=str(self.task_data.get("taskname") or ""),
                parent_path=self._quality_parent(parent_path) or None,
                context_hint=eff_ctx_hint or None,
                mutate_state=True,
            )
            self.quality_state_dirty = True
            self.quality_waiting_ep_keys.add(decision.ep_key)
            self.quality_waiting_count = len(self.quality_waiting_ep_keys - self.quality_saved_ep_keys)
            self._line(f"等待高画质: {decision.reason} file={label}")
            return False
        if decision.action == "save_wait_fallback":
            self._line(f"画质兜底放行: {decision.reason} file={label}")
        return True

    def _evaluate_quality_gate(
        self,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
        parent_path: str = "",
        context_hint: str = "",
    ) -> Any:
        """v2.59.0 Stage 1: 对候选视频执行枪版/体积/纯DV过滤与等待高画质窗口判定。"""
        decision = self._precheck_quality_gate(
            origin_name=origin_name,
            file_size=file_size,
            context_label=context_label,
            parent_path=parent_path,
            context_hint=context_hint,
        )
        if decision is None:
            return None
        self._commit_quality_decision(
            decision,
            origin_name=origin_name,
            file_size=file_size,
            context_label=context_label,
            parent_path=parent_path,
            context_hint=context_hint,
        )
        return decision

    @staticmethod
    def _norm_cloud_path(raw: str | None) -> str:
        text = str(raw or "").strip().replace("\\", "/")
        if not text:
            return ""
        stripped = text.strip("/")
        return "/" if not stripped else "/" + stripped

    def _compose_saved_full_path(self, *, dest_relative_path: str, file_name: str) -> tuple[str, str]:
        base_save = self._norm_cloud_path(self.task_data.get("savepath") or "/") or "/"
        rel_clean = str(dest_relative_path or "").strip().strip("/")
        if rel_clean:
            dir_path = f"{base_save.rstrip('/')}/{rel_clean}" if base_save != "/" else f"/{rel_clean}"
        else:
            dir_path = base_save
        fn = str(file_name or "").strip().lstrip("/")
        full_path = f"{dir_path.rstrip('/')}/{fn}" if (dir_path != "/" and fn) else (f"/{fn}" if fn else dir_path)
        return dir_path, full_path

    def _would_collide_with_replace_target(
        self,
        *,
        target_name: str,
        dest_relative_path: str,
        replace_target: Any,
    ) -> bool:
        if replace_target is None or not target_name:
            return False
        from app.services.drama_upgrade_identity import account_id
        current = account_id(self.task_data.get("_runtime_account_id") or getattr(self, "account_id", None))
        previous = account_id(getattr(replace_target, "account_id", None))
        if current and previous and current != previous:
            return False  # 另一个账号的同名文件不会占用当前目录，必须先完成新文件改名。
        old_full_path = self._norm_cloud_path(getattr(replace_target, "full_path", None))
        if not old_full_path:
            return False
        _dir_p, cand_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=target_name,
        )
        return cand_full_path.lower() == old_full_path.lower()

    @staticmethod
    def _resolve_dl2_drive_key(eff_drive: str) -> str:
        from app.core.playback_contract import DL2_DRIVE_SPECS

        low = str(eff_drive or "").strip().lower()
        if not low:
            return ""
        if low in DL2_DRIVE_SPECS:
            return low
        for spec_key, spec in DL2_DRIVE_SPECS.items():
            if str(getattr(spec, "drive_type", "") or "").strip().lower() == low:
                return str(spec_key)
        return low

    def _evict_upgrade_playback_cache(self, eff_drive: str, old_full_path: str) -> None:
        clean = str(old_full_path or "").strip().lstrip("/")
        dl2_key = self._resolve_dl2_drive_key(eff_drive)
        if not dl2_key or not clean:
            return
        try:
            from app.services import playback_sync

            playback_sync.evict_playback_path_cache(drive_key=dl2_key, clean_path=clean)
        except Exception as exc:
            logger.debug("drama_quality_upgrade evict_playback_path_cache skipped drive=%s path=%s err=%s", dl2_key, clean, exc)

    def _cleanup_upgrade_strm_after_rename_failure(self) -> None:
        """延迟碰撞重命名失败时补删旧 .strm，防磁盘残留坏链（护栏 G-2）。"""
        pending = getattr(self, "_pending_upgrade_strm_sync", None)
        if isinstance(pending, dict) and pending.get("token"):
            self._line("WARN: 改名失败，已保留洗版记录和原 STRM，下次追剧时重试")
            return
        self._pending_upgrade_strm_sync = None
        if not getattr(self, "_last_upgrade_preserved_strm", False) and not isinstance(pending, dict):
            return
        ctx = getattr(self, "_last_upgrade_strm_fallback_ctx", None)
        self._last_upgrade_preserved_strm = False
        self._last_upgrade_strm_fallback_ctx = None
        if isinstance(ctx, tuple) and len(ctx) == 3:
            old_fid, old_full_path, acc_id = ctx
        elif isinstance(pending, dict):
            old_fid = str(pending.get("old_fid") or "")
            old_full_path = str(pending.get("old_full_path") or "")
            acc_id = int(pending.get("acc_id") or 0)
        else:
            return
        if not old_full_path or int(acc_id or 0) <= 0:
            return
        try:
            from app.db import session as _db_session
            from app.models.drive_account import DriveAccount
            from app.services.dl302_strm_parts.delete_sync import apply_instant_cloud_delete_strm_sync

            with _db_session.SessionLocal() as db:
                acc_row = db.get(DriveAccount, int(acc_id))
                if acc_row is not None:
                    apply_instant_cloud_delete_strm_sync(
                        db,
                        account=acc_row,
                        deleted_items=[{"fid": str(old_fid or ""), "path": str(old_full_path), "is_dir": False}],
                        trigger="drama_quality_upgrade_rename_failed",
                    )
                    db.commit()
        except Exception as exc:
            logger.warning("drama_quality_upgrade fallback strm cleanup failed path=%s err=%s", old_full_path, exc)

    def _finalize_pending_upgrade_strm_sync(
        self,
        *,
        final_fid: str,
        final_name: str,
        dest_relative_path: str = "",
        file_size: int = 0,
    ) -> None:
        """[P0-6] 延迟重命名彻底落盘后执行跨格式/异名洗版 `.strm` 与 MediaInfo 精准同步。"""
        pending = getattr(self, "_pending_upgrade_strm_sync", None)
        if isinstance(pending, dict) and pending.get("token"):
            from .upgrade_recovery import finish
            if posixpath.basename(pending["target"]) != final_name:
                raise OSError("洗版目标与待同步记录不符")
            finish(self, pending, final_fid)
            return
        self._pending_upgrade_strm_sync = None
        if not isinstance(pending, dict):
            return
        acc_id = int(pending.get("acc_id") or 0)
        old_full_path = str(pending.get("old_full_path") or "")
        old_fid = str(pending.get("old_fid") or "")
        eff_size = int(file_size or pending.get("new_size") or 0)
        if acc_id <= 0 or not old_full_path or not final_name:
            return
        _d, new_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=final_name,
        )
        try:
            from app.db import session as _db_session
            from app.models.drive_account import DriveAccount
            from app.services.drama_episode_slot import sync_strm_after_cross_format_wash

            with _db_session.SessionLocal() as db:
                acc_row = db.get(DriveAccount, acc_id)
                if acc_row is not None:
                    sync_strm_after_cross_format_wash(
                        db,
                        account=acc_row,
                        old_full_path=old_full_path,
                        old_fid=old_fid,
                        new_full_path=new_full_path,
                        new_fid=str(final_fid or ""),
                        new_size=eff_size,
                        trigger="drama_quality_upgrade",
                    )
                    db.commit()
        except Exception as exc:
            logger.warning("drama_quality_upgrade finalize_pending_strm_sync failed path=%s err=%s", new_full_path, exc)

    def _record_upgrade_outcome(self, old_deleted, skip_reason="", *, ep_key, old_quality, new_quality_label,
                                old_file_name, final_name, old_full_path, old_fid, new_full_path, eff_fid):
        from app.services.drama_quality_policy import record_upgraded_episode
        if not old_deleted and skip_reason in {"disabled", "manual_review"}:
            return  # 模拟与未确认的回收不得写入洗版成功计数和冷却窗口。
        record_upgraded_episode(
            self.quality_state,
            ep_key,
            from_quality=old_quality,
            to_quality=new_quality_label,
            old_name=old_file_name,
            new_name=final_name,
            old_deleted=old_deleted,
            now_utc=self.quality_now_utc,
        )
        self.quality_state_dirty = True
        self.quality_upgrade_count += 1
        self.quality_upgraded_details.append(
            {
                "ep_key": ep_key,
                "from_quality": old_quality,
                "to_quality": new_quality_label,
                "old_path": old_full_path,
                "old_fid": old_fid,
                "new_path": new_full_path,
                "new_fid": eff_fid,
                "old_deleted": bool(old_deleted),
                "skip_delete_reason": skip_reason,
            }
        )

        # 2. 暂存目录 / 跨目录监控接管分流：保留媒体库旧文件交由后续监控整理替换，防断片
    def _finish_after_wash(self, callback, *args):
        self._wash_plan.pending.append(partial(callback, *args))

    def _handle_post_save_upgrade_replace(
        self,
        *,
        saved_fid: str,
        final_name: str,
        dest_relative_path: str,
        ep_key: str,
        new_quality_label: str,
        replace_target: Any,
        planned_target_name: str = "",
        file_size: int = 0,
    ) -> tuple[bool, str]:
        """v2.59.0 + v3.3.1 (护栏 G-2): 先落地校验、再安全删旧闭环（同名洗版保 .strm/Emby 进度、跨目录 monitor 移交、精准驱逐 302 缓存）。"""
        from app.services.drama_upgrade_identity import account_id
        from app.services.dl302_strm import is_staging_path
        from app.services.lsdir_engine.profiles import get_drive_scan_profile

        self._last_upgrade_preserved_strm = False
        self._last_upgrade_strm_fallback_ctx = None
        self._pending_upgrade_strm_sync = None

        eff_fid = str(saved_fid or "").strip()
        if self.coexist:
            return False, eff_fid
        if not eff_fid or replace_target is None:
            self._line("WARN: 洗版待人工确认，新文件尚未确认落盘，已保留旧文件")
            return False, eff_fid

        old_fid = str(getattr(replace_target, "fid", "") or "").strip()
        old_full_path = self._norm_cloud_path(getattr(replace_target, "full_path", None))
        old_file_name = str(getattr(replace_target, "file_name", "") or "").strip()
        old_quality = str(getattr(replace_target, "quality_label", "") or "unknown")
        old_acc_id = getattr(replace_target, "account_id", None)
        old_acc_name = str(getattr(replace_target, "account_name", "") or "").strip()
        old_drive_type = str(getattr(replace_target, "drive_type", "") or "").strip().lower()
        if old_drive_type == "189":
            old_drive_type = "cloud189"

        cur_drive_type_pre = str(
            self.task_data.get("_runtime_drive_type")
            or getattr(self, "drive_type", None)
            or getattr(self.adapter, "DRIVE_TYPE", None)
            or ""
        ).strip().lower()
        if cur_drive_type_pre == "189":
            cur_drive_type_pre = "cloud189"
        is_path_mode_drive = get_drive_scan_profile(old_drive_type or cur_drive_type_pre).dir_id_mode == "path"

        savepath_raw = str(self.task_data.get("savepath") or "").strip()
        new_dir_path, new_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=final_name,
        )
        planned_name = str(planned_target_name or final_name or "").strip() or final_name
        _planned_dir, planned_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=planned_name,
        )
        from app.services.drama_episode_slot import classify_upgrade_strm_relation

        strm_relation = classify_upgrade_strm_relation(old_full_path, planned_full_path)
        is_same_final_path = strm_relation == "exact_same_path"
        defer_strm_sync = bool(final_name != planned_name)

        # 1. 防自删核验：必须存在有效旧定位；非路径型网盘当 old_fid 与 eff_fid 不同时允许按 fids=[old_fid] 删旧
        if not old_fid and not old_full_path:
            self._line("WARN: 洗版待人工确认，缺少旧文件标识和路径，已保留旧文件")
            return False, eff_fid
        same_fid = bool(old_fid and eff_fid == old_fid)
        same_path_block = bool(
            old_full_path
            and new_full_path.lower() == old_full_path.lower()
            and (not old_fid or is_path_mode_drive)
        )
        if same_fid or same_path_block:
            self._line(
                "WARN: 洗版待人工确认，新旧文件标识或路径重叠，已保留旧文件（防误删刚落盘新文件）"
            )
            return False, eff_fid

        from functools import partial
        _record_outcome = partial(
            self._record_upgrade_outcome, ep_key=ep_key, old_quality=old_quality, new_quality_label=new_quality_label,
            old_file_name=old_file_name, final_name=final_name, old_full_path=old_full_path, old_fid=old_fid,
            new_full_path=new_full_path, eff_fid=eff_fid,
        )
        if is_staging_path(savepath_raw) or is_staging_path(new_dir_path):
            self._line(
                f"INFO: 洗版转存落点为暂存目录（{new_dir_path}），不在此处删除媒体库旧文件（{old_full_path or old_fid}），交由后续监控整理替换"
            )
            _record_outcome(False, "staging_path")
            return False, eff_fid
        old_dir_path = (posixpath.dirname(old_full_path) or "/") if old_full_path else ""
        if (
            str(self.task_data.get("_ingest_owner") or "").strip().lower() == "monitor"
            and old_dir_path
            and new_dir_path.rstrip("/").lower() != old_dir_path.rstrip("/").lower()
        ):
            self._line(
                f"INFO: 跨目录洗版由活跃监控源接管（{new_dir_path} ≠ {old_dir_path}），保留媒体库旧文件待监控入库升级替换"
            )
            _record_outcome(False, "monitor_handoff")
            return False, eff_fid

        # 3. 策略为保留旧文件（old_file_action == "keep"）
        if self.quality_policy is None or self.quality_policy.old_file_action != "recycle":
            self._line(
                f"INFO: 洗版升级完成（{ep_key}: {old_quality} → {new_quality_label}），策略为保留旧文件（keep）：{old_full_path or old_fid}"
            )
            _record_outcome(False, "keep_policy")
            return False, eff_fid

        from app.services._parts_b7_fix3.receipts import verify_upgrade
        from app.core.net_safety import scrub_sensitive_text
        try:
            require_wash_ready(self)
            parent = verify_upgrade(self, eff_fid, new_dir_path, final_name, file_size)
        except Exception as exc:
            self._line(f"WARN: 洗版落盘核验失败，保留旧文件。{scrub_sensitive_text(str(exc))}")
            _record_outcome(False, "unverified_receipt")
            return False, eff_fid

        # 跨号回收与同账号改名、缓存和播放路径处理完全隔离。
        current = self.task_data.get("_runtime_account_id")
        if current is None:
            current = getattr(self, "account_id", None)
        if not account_id(old_acc_id) or account_id(old_acc_id) != account_id(current):
            from app.services.drama_upgrade_trash import recycle_upgrade
            if defer_strm_sync or self.task_data.get("_cross_drive_trial"):
                self._line("WARN: 跨账号洗版待人工确认，新文件尚未完成改名或仅在试存，保留旧文件")
                return False, eff_fid
            return recycle_upgrade(self, replace_target, account_id(current),
                dict(fid=eff_fid, path=new_full_path, size=file_size), _record_outcome)

        acc_ok, cur_acc_id, cur_acc_name, eff_drive = self._validate_upgrade_account_and_drive(
            old_acc_id=old_acc_id,
            old_acc_name=old_acc_name,
            old_drive_type=old_drive_type,
            old_full_path=old_full_path,
            old_fid=old_fid,
            record_outcome=_record_outcome,
        )
        if not acc_ok:
            return False, eff_fid

        if defer_strm_sync:
            from .upgrade_recovery import prepare, abort_if_unchanged
            try:
                intent = prepare(self, account_id=cur_acc_id, account_name=cur_acc_name, drive=eff_drive,
                        source=new_full_path, target=planned_full_path, saved_fid=eff_fid,
                        old_fid=old_fid, old_path=old_full_path, size=file_size, relation=strm_relation,
                        quality=dict(ep_key=ep_key, old=old_quality, new=new_quality_label))
            except Exception as exc:
                self._line(f"WARN: 洗版未能准备恢复记录，保留旧文件。{scrub_sensitive_text(str(exc))}")
                return False, eff_fid
        result = self._execute_same_account_upgrade_trash(
            old_acc_id=int(old_acc_id),
            eff_fid=eff_fid,
            old_fid=old_fid,
            old_full_path=old_full_path,
            old_quality=old_quality,
            new_dir_path=new_dir_path,
            new_full_path=planned_full_path if is_same_final_path else new_full_path,
            cur_acc_id=int(cur_acc_id),
            cur_acc_name=cur_acc_name,
            eff_drive=eff_drive,
            ep_key=ep_key,
            new_quality_label=new_quality_label,
            record_outcome=_record_outcome,
            is_same_final_path=is_same_final_path,
            strm_relation=strm_relation,
            defer_strm_sync=defer_strm_sync,
            file_size=int(file_size or 0),
            pending_token=intent["token"] if defer_strm_sync else None,
            landed_name=final_name,
        )
        if defer_strm_sync and not result[0] and self._pending_upgrade_strm_sync:
            abort_if_unchanged(self, intent, parent)
        return result
