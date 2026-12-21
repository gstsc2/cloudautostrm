"""v3.2.0-r16: 追剧洗版账号安全校验、旧文件移旧与库集数判重辅助 Mixin（保持全文件 <800L）。"""

from __future__ import annotations

from functools import wraps
import logging
import posixpath
from typing import Any

logger = logging.getLogger(__name__)


class WashPlan:
    """One execution may span root seasons, nested directories and many save calls."""

    def __init__(self):
        self.pending = []
        self.proofs = {}
        self.recorded = {}
        self.complete = True
        self.ready = False
        self.paths_verified = False

    def observe(self, saved, expected, proofs):
        if (len(saved) != expected or len(proofs) != expected or set(saved) != proofs.keys()
                or self.proofs.keys() & proofs.keys()):
            self.complete = False
        self.proofs.update(proofs)

    def persist_history(self, runner):
        """Checkpoint verified landings now and amend them if a later rename changes the receipt."""
        from app.services.drama_writer_scope import persist_batch_history

        if runner.task_data.get("_cross_drive_trial"):
            return
        changed, previous = {}, []
        for entry in runner.saved_history_entries:
            key = entry.get("relative_dir", ""), entry["origin_name"]
            before = self.recorded.get(key)
            if before and (before["saved_fid"], before["target_name"]) == (entry["saved_fid"], entry["target_name"]):
                continue
            if before:
                previous.append(before)
            changed[key] = entry
        if changed:
            persist_batch_history(runner.task_data, list(changed.values()), previous=previous)
            self.recorded.update(changed)

    def finish(self, runner):
        if not self.pending:
            return
        from app.services._parts_b7_fix3.receipts import verify_plan

        runner._verified_receipts = self.proofs
        if self.complete and self.proofs and not runner.partial_reason and not runner._subdir_sync_failures:
            self.paths_verified = verify_plan(runner, self.proofs)
            # Keeping the old file needs no destructive path authorization.
            policy = getattr(runner, "quality_policy", None)
            self.ready = self.paths_verified or getattr(policy, "old_file_action", None) != "recycle"
        if not self.ready:
            runner._line("洗版计划未全部核验，保留所有旧文件")
        for callback in self.pending:
            callback()


def wash_scope(fn):
    """Nested calls join the outer plan. An exception abandons all pending recycling."""
    @wraps(fn)
    def run(self, *args, **kwargs):
        if getattr(self, "_wash_plan", None) is not None:
            return fn(self, *args, **kwargs)
        self._wash_plan = WashPlan()
        self._verified_receipts, self._pending_rename = {}, False
        self._renamed_fids_map.clear()
        try:
            result = fn(self, *args, **kwargs)
            self._wash_plan.finish(self)
            return result
        finally:
            self._wash_plan = None

    return run


def require_wash_ready(runner):
    plan = getattr(runner, "_wash_plan", None)
    if (plan is not None and not (plan.ready and plan.paths_verified)) or runner.partial_reason or runner._subdir_sync_failures:
        raise RuntimeError("整份洗版计划尚未确认落盘，保留旧文件")


class DramaPostHooksUpgradeMixin:
    def _defer_upgrade(self, node, destination, target, ep_key, quality, old, size):
        """Only recycling and a rename that needs the old name freed depend on the whole plan."""
        def recycle():
            data = node.data
            name, fid, relative = data["file_name_re"], data["fid"], data["relative_dir"]
            deleted = False
            if self._wash_plan.ready:
                deleted, fid = self._handle_post_save_upgrade_replace(
                    saved_fid=fid, final_name=name, dest_relative_path=relative, ep_key=str(ep_key or ""),
                    new_quality_label=str(quality or "unknown"), replace_target=old,
                    planned_target_name=target, file_size=int(size or 0))
            if deleted and fid and name != target:
                if not self._rename_one(fid=fid, origin=name, target=target):
                    self._cleanup_upgrade_strm_after_rename_failure()
                    raise OSError("洗版改名失败，已保留恢复记录")
                fid = self._last_renamed_fid or fid
                node.tag = node.tag.removesuffix(name) + target
                self._line(f"重命名: {name} → {target}")
                name = target
            if (name, fid) != (data["file_name_re"], data["fid"]):
                data.update(file_name_re=name, fid=fid)
                self._record_final_history_entry(origin_name=data["file_name"], final_name=name, fid=fid,
                                                 relative_dir=relative, file_size=size)
                self._wash_plan.persist_history(self)
            if deleted and fid:
                self._finalize_pending_upgrade_strm_sync(
                    final_fid=fid, final_name=name, dest_relative_path=relative, file_size=int(size or 0))
            if destination:
                destination.record_saved(name, fid)

        self._finish_after_wash(recycle)

    def _validate_upgrade_account_and_drive(
        self,
        *,
        old_acc_id: Any,
        old_acc_name: str,
        old_drive_type: str,
        old_full_path: str,
        old_fid: str,
        record_outcome: Any,
    ) -> tuple[bool, int, str, str]:
        from app.services import drive_trash

        cur_acc_name = str(
            self.task_data.get("_runtime_account_name")
            or getattr(self, "account_name", None)
            or getattr(self.adapter, "account_name", None)
            or self.task_data.get("account_name")
            or ""
        ).strip()
        cur_acc_id = self.task_data.get("_runtime_account_id")
        if cur_acc_id is None:
            cur_acc_id = getattr(self, "account_id", None)
        cur_drive_type = str(
            self.task_data.get("_runtime_drive_type")
            or getattr(self, "drive_type", None)
            or getattr(self.adapter, "DRIVE_TYPE", None)
            or ""
        ).strip().lower()
        if cur_drive_type == "189":
            cur_drive_type = "cloud189"

        if (
            not cur_acc_name
            or not old_acc_name
            or cur_acc_name != old_acc_name
            or cur_acc_id is None
            or old_acc_id is None
            or int(cur_acc_id) <= 0
            or int(old_acc_id) <= 0
            or int(cur_acc_id) != int(old_acc_id)
            or (old_drive_type and cur_drive_type and old_drive_type != cur_drive_type)
        ):
            self._line(
                f"WARN: 洗版安全拦截（跨账号保护）：旧文件归属账号 {old_acc_name}(id={old_acc_id}) "
                f"与当前账号 {cur_acc_name}(id={cur_acc_id}) 不一致，保留旧文件不删"
            )
            record_outcome(False, "cross_account")
            return False, 0, cur_acc_name, old_drive_type or cur_drive_type

        eff_drive = old_drive_type or cur_drive_type
        safe, semantics, _ = drive_trash.get_drive_safe_trash_capability(eff_drive)
        if not safe:
            self._line(f"WARN: 洗版安全拦截，网盘 {eff_drive}（{semantics}）不支持可恢复删除，已阻断物理强删，保留旧文件")
            record_outcome(False, "unsafe_drive_blocked")
            return False, int(cur_acc_id), cur_acc_name, eff_drive
        return True, int(cur_acc_id), cur_acc_name, eff_drive

    def _sync_upgrade_post_trash_strm(
        self, db: Any, *, acc_row: Any, cur_acc_id: int, eff_drive: str,
        synced_fid: str, eff_fid: str, old_full_path: str, new_full_path: str, parent_dir: str,
        is_same_final_path: bool, strm_relation: str, defer_strm_sync: bool, file_size: int,
    ) -> None:
        from app.services.drama_episode_slot import _upsert_lsdir_cache_file_row, sync_strm_after_cross_format_wash

        if is_same_final_path:
            self._last_upgrade_preserved_strm = True
            self._last_upgrade_strm_fallback_ctx = (synced_fid, old_full_path, int(cur_acc_id))
            if defer_strm_sync:
                if not getattr(self, "_pending_upgrade_strm_sync", None):
                    self._pending_upgrade_strm_sync = dict(relation=strm_relation, old_fid=synced_fid,
                        old_full_path=old_full_path, acc_id=cur_acc_id, new_size=file_size)
                return
            sync_strm_after_cross_format_wash(
                db, account=acc_row, old_full_path=old_full_path, old_fid=synced_fid,
                new_full_path=new_full_path, new_fid=eff_fid, new_size=file_size, trigger="drama_quality_upgrade")
            self._line(f"INFO: 同名洗版保留本地 .strm（保 Emby 已看进度），精准驱逐直链缓存并局部刷新元数据：{old_full_path}")
            return
        if defer_strm_sync:
            self._pending_upgrade_strm_sync = getattr(self, "_pending_upgrade_strm_sync", None) or {"relation": strm_relation, "old_fid": synced_fid, "old_full_path": old_full_path, "acc_id": int(cur_acc_id), "new_size": int(file_size or 0)}
            if strm_relation == "same_strm_stem":
                self._last_upgrade_preserved_strm = True
                self._last_upgrade_strm_fallback_ctx = (synced_fid, old_full_path, int(cur_acc_id))
                self._line(f"INFO: 跨格式同 Stem 洗版保留本地 .strm（保 Emby 已看进度），待最终重命名后就地更新直链：{old_full_path}")
            return
        if strm_relation == "same_strm_stem":
            self._last_upgrade_preserved_strm = True
            self._last_upgrade_strm_fallback_ctx = (synced_fid, old_full_path, int(cur_acc_id))
            self._line(f"INFO: 跨格式同 Stem 洗版保留本地 .strm（保 Emby 已看进度），就地更新直链并清理旧 MediaInfo：{old_full_path} → {new_full_path}")
        try:
            sync_strm_after_cross_format_wash(
                db, account=acc_row, old_full_path=old_full_path, old_fid=synced_fid,
                new_full_path=new_full_path, new_fid=eff_fid, new_size=int(file_size or 0), trigger="drama_quality_upgrade",
            )
        except Exception as strm_exc:
            logger.warning("drama_quality_upgrade strm sync skipped: %s", strm_exc)

    def _execute_same_account_upgrade_trash(
        self,
        *,
        old_acc_id: int,
        eff_fid: str,
        old_fid: str,
        old_full_path: str,
        old_quality: str,
        new_dir_path: str,
        new_full_path: str,
        cur_acc_id: int,
        cur_acc_name: str,
        eff_drive: str,
        ep_key: str,
        new_quality_label: str,
        record_outcome: Any,
        is_same_final_path: bool = False,
        strm_relation: str = "diff_strm_stem",
        defer_strm_sync: bool = False,
        file_size: int = 0,
        pending_token: str | None = None,
        landed_name: str = "",
    ) -> tuple[bool, str]:
        from app.db import session as _db_session
        from app.models.drive_account import DriveAccount
        from app.services import drive_trash
        from app.services.cache_freshness_coordinator import notify_mutation

        from .upgrade_recovery import abort
        bound_name = getattr(self.adapter, "account_name", None)
        bound_drive = getattr(self.adapter, "DRIVE_TYPE", None)
        if (old_acc_id != cur_acc_id or old_acc_id <= 0 or (bound_name and bound_name != cur_acc_name)
                or (bound_drive and ("cloud189" if bound_drive == "189" else bound_drive) != eff_drive)):
            self._line("WARN: 旧文件与当前登录账号不一致，已保留旧文件")
            if pending_token:
                abort(self, pending_token)
            record_outcome(False, "account_mismatch")
            return False, eff_fid
        try:
            with _db_session.SessionLocal() as db:
                from app.services.delete_protection import snapshot_sources
                before = snapshot_sources(db, cur_acc_id, [{"path": old_full_path}])
                previous, version = before.get(old_full_path) or ("", "")
                db.commit()
                from app.services._parts_b7_fix3.receipts import verify_upgrade
                require_wash_ready(self)
                verify_upgrade(self, eff_fid, new_dir_path, landed_name, file_size)
                trash_res = drive_trash.trash_drive_files(
                    db,
                    account_id=old_acc_id,
                    fids=[old_fid] if old_fid else None,
                    paths=[old_full_path] if not old_fid and old_full_path else None,
                    dry_run=False,
                    confirm=True,
                    permanent=False,
                    deleted_by="drama_quality_upgrade",
                    reason=f"自动洗版升级 {ep_key}（{old_quality} → {new_quality_label}）",
                    trigger="drama_quality_upgrade",
                    adapter_override=self.adapter,
                    sync_strm_delete=False,
                    require_safe_trash=True,
                    path_hints={old_fid: old_full_path} if (old_fid and old_full_path) else None,
                )
                if not isinstance(trash_res, dict) or not bool(trash_res.get("ok")) or int(trash_res.get("trashed_count") or 0) <= 0:
                    msg = str((trash_res or {}).get("message") or "未删除任何文件") if isinstance(trash_res, dict) else "返回异常"
                    self._line(f"WARN: 洗版旧文件安全删除未生效（新文件已保留）：{msg}")
                    if pending_token and isinstance(trash_res, dict) and str(trash_res.get("trashed_count")) == "0":
                        abort(self, pending_token)
                    record_outcome(False, "trash_noop")
                    return False, eff_fid

                acc_row = db.get(DriveAccount, int(cur_acc_id))
                parent_dir = posixpath.dirname(old_full_path) or "/" if old_full_path else new_dir_path
                try:
                    notify_mutation(
                        acc_row if acc_row is not None else {"id": int(cur_acc_id), "name": cur_acc_name, "drive_type": eff_drive},
                        [parent_dir],
                        write_through_done=True,
                        invalidate_adapter_cache=True,
                        source=f"drama_quality_upgrade:task_id={int(self.task_data.get('task_id') or 0)}",
                        wake_monitor=False,
                    )
                except Exception as mut_exc:
                    logger.warning("drama_quality_upgrade notify_mutation skipped: %s", mut_exc)

                if acc_row is not None and old_full_path:
                    res_targets = trash_res.get("targets") if isinstance(trash_res, dict) else None
                    synced_fid = (
                        str(res_targets[0].get("fid") or "").strip()
                        if isinstance(res_targets, list) and res_targets and isinstance(res_targets[0], dict)
                        else ""
                    ) or old_fid
                    if not defer_strm_sync:
                        from app.services.media_lineage.store import relocate_lineage
                        relocate_lineage(db, acc_row, eff_fid, new_full_path, eff_fid, new_full_path,
                                         replaced_fid=synced_fid)
                    self._sync_upgrade_post_trash_strm(
                        db, acc_row=acc_row, cur_acc_id=int(cur_acc_id), eff_drive=eff_drive,
                        synced_fid=synced_fid, eff_fid=eff_fid, old_full_path=old_full_path,
                        new_full_path=new_full_path, parent_dir=parent_dir,
                        is_same_final_path=is_same_final_path, strm_relation=strm_relation,
                        defer_strm_sync=defer_strm_sync, file_size=int(file_size or 0),
                    )

                if old_full_path:
                    self._evict_upgrade_playback_cache(eff_drive, old_full_path)
                    from app.services import core_client

                    core_client.mark_media_replicas_orphaned(
                        db,
                        account_id=int(cur_acc_id),
                        rel_paths=[old_full_path],
                        source_fid=old_fid or previous,
                        source_version=version if previous in (old_fid, "") or not old_fid else "",
                    )
                    if acc_row is not None:
                        db.expunge(acc_row)
                    db.commit()

            if old_full_path and not defer_strm_sync:
                from app.services import core_client

                core_client.notify_cas_source_lifecycle_change(
                    event="upgrade_replace",
                    account_id=int(cur_acc_id),
                    rel_paths=[old_full_path],
                    new_rel_path=new_full_path or None,
                )
                if acc_row is not None and is_same_final_path:
                    from app.services.dl302_strm_parts.media_refresh import refresh_media_for_same_name_upgrade
                    try:
                        with _db_session.session_scope() as refresh_db:
                            refresh_media_for_same_name_upgrade(
                                refresh_db, account=acc_row, media_path=new_full_path or old_full_path,
                                fallback_dir=parent_dir)
                    except Exception as exc:
                        logger.warning("同名洗版媒体库刷新失败：%s", exc)

            self._line(
                f"OK: 洗版升级完成并安全移旧入回收站/隔离区 {ep_key}（{old_quality} → {new_quality_label}）：{old_full_path or old_fid}"
            )
            if not defer_strm_sync:
                record_outcome(True, "")
            return True, eff_fid
        except Exception as trash_exc:
            from app.core.net_safety import scrub_sensitive_text
            err_text = scrub_sensitive_text(str(trash_exc).strip() or type(trash_exc).__name__)
            self._line(f"WARN: 洗版旧文件安全删除失败（新文件已保留）：{err_text}")
            logger.warning("drama_quality_upgrade safe trash failed ep=%s old=%s err=%s", ep_key, old_full_path or old_fid, err_text)
            record_outcome(False, f"trash_error:{err_text[:80]}")
            return False, eff_fid

    def _check_library_episode_dedup(
        self,
        origin_name: str,
        target_name: str | None = None,
        *,
        file_size: int | None = None,
        only_after_only: bool = False,
        full_path: str = "",
    ) -> tuple[bool, str | None]:
        """F-078 + R2-125: 按「作品 + 季/集/期号」及电影三级退化比对目标媒体库已有条目，并检查 extra.only_after_episode。"""
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        only_after_ep: int | None = None
        only_after_sn: int | None = None
        raw_ep = extra.get("only_after_episode")
        if raw_ep not in (None, "", 0, "0"):
            try:
                val = int(raw_ep)
                if val > 0:
                    only_after_ep = val
            except Exception as exc:
                logger.debug("解析 only_after_episode 失败: %s", exc)
        raw_sn = extra.get("only_after_season")
        if raw_sn not in (None, "", 0, "0"):
            try:
                val = int(raw_sn)
                if val > 0:
                    only_after_sn = val
            except Exception as exc:
                logger.debug("解析 only_after_season 失败: %s", exc)
        existing_keys = set() if only_after_only or self.coexist else self.task_data.get("library_existing_episodes")
        if not existing_keys and only_after_ep is None and only_after_sn is None:
            return False, None
        from app.services.library_episode_dedup import should_skip_by_episode_dedup

        task_tmdb_id = self.task_data.get("tmdb_id")
        media_type = self.task_data.get("tmdb_media_type")
        taskname = str(self.task_data.get("taskname") or "")
        size_int: int | None = None
        if file_size is not None:
            try:
                size_int = int(file_size)
            except (TypeError, ValueError):
                size_int = None

        for cand in (origin_name, target_name):
            if not cand:
                continue
            skip, reason = should_skip_by_episode_dedup(
                cand,
                existing_keys=existing_keys,
                only_after_episode=only_after_ep,
                only_after_season=only_after_sn,
                file_size=size_int,
                task_tmdb_id=task_tmdb_id,
                media_type=media_type,
                taskname=taskname,
                full_path=full_path,
                task_tmdb_title=str(self.task_data.get("tmdb_series_title") or ""),
            )
            if skip:
                return True, reason
        return False, None
