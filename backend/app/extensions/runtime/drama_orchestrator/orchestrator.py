"""v2.66.0: 追剧任务总编排器 (`DramaTaskExecutor` + `DramaRunOrchestrator`)。

职责：
1. `DramaTaskExecutor`：组合 5 个 `<800L` 职责 Mixin，将 `execute()` 拆为 4 个清晰阶段，
   修复 `transferred_history_json` 写入时机（重命名落地后写入最终名与规范 `(season, ep)`），
   支持 `IngestOwnership` 重命名移交与 `delete_then_resave` `StorageMutationEvent` 发射；
2. `DramaRunOrchestrator`：统一接管 6 个追剧执行入口（`run_single`/`run_all`/`stream_run_single`/
   `stream_run_all`/`scheduled_run`/`run_once`），统一 `keep_runtime_tree=True`、后置联动与
   `drama_share_repair` 合并入 `drama_share_autoupdate` 的统一修复调度。
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Callable

from natsort import natsorted
from treelib import Tree

from app.core.errors import bad_request
from app.core.settings import settings
from app.services.drama_share_expiry import share_failure_message
from app.extensions.runtime.drama_orchestrator.common import (
    DramaExecutorCoreMixin,
    DramaPlanItem,
    SkipTask,
    _get_fid,
    _get_name,
    _is_dir,
    _normalize_name,
    evaluate_drama_schedule_skip_reason,
)
from app.extensions.runtime.drama_orchestrator.post_hooks import DramaPostHooksMixin
from .post_hooks_upgrade import wash_scope
from app.extensions.runtime.drama_orchestrator.rename_stage import DramaRenameStageMixin
from app.extensions.runtime.drama_orchestrator.season_subdir import season_dir_number
from app.extensions.runtime.drama_orchestrator.share_plan import DramaSharePlanMixin
from app.extensions.runtime.drama_orchestrator.transfer_runner import DramaTransferRunnerMixin
from app.extensions.runtime.retry_utils import RetryResult, summarize_payload

logger = logging.getLogger(__name__)


class _SeasonDirectories:
    """Match only structural season folders at every depth of a mixed share."""

    @staticmethod
    def search(name: str) -> bool:
        return season_dir_number(name) is not None


class DramaTaskExecutor(
    DramaExecutorCoreMixin,
    DramaPostHooksMixin,
    DramaTransferRunnerMixin,
    DramaSharePlanMixin,
    DramaRenameStageMixin,
):
    def _handoff_rename(self) -> bool:
        # A downstream monitor cannot reconstruct per-file version labels.
        if self.destinations and self.destinations.derived_label_used:
            return False
        return super()._handoff_rename()

    def execute(self) -> Tree:
        from .upgrade_recovery import resume
        resume(self)
        ctx = self._execute_prepare_share_context()
        tree = Tree()
        tree.create_node(str(self.task_data.get("taskname") or ""), "root")

        compiled_subdir, unwrap_single_wrapper, mode = self._execute_resolve_subdir_strategy(ctx)
        self._set_stage("plan_transfer")
        self._section("生成转存计划")
        plan = self._plan_transfer(share_files=self._iter_files(ctx["root_files"]), dest_file_list=ctx["dest_file_list"])
        self.destinations.root.fid = ctx["dest_root_fid"]
        self._line(f"待转存文件数: {len(plan)}")
        if self.task_data.get("_cross_drive_trial"):
            from app.services.drama_cross_progress import validate_trial_plan
            validate_trial_plan(plan, ctx["savepath"])
            if compiled_subdir:
                self._preflight_trial_dirs(ctx, compiled_subdir, unwrap_single_wrapper)
        self._execute_transfers(ctx, plan, tree, compiled_subdir, unwrap_single_wrapper, mode)
        return self._execute_finalize_tree(tree=tree, had_root_plan=bool(plan))

    @wash_scope
    def _execute_transfers(self, ctx, plan, tree, compiled_subdir, unwrap_single_wrapper, mode):
        if plan:
            ctx["dest_root_fid"] = self._execute_root_plan_and_rename(ctx=ctx, plan=plan, tree=tree)
        if compiled_subdir:
            self._execute_sync_subdirs(
                ctx=ctx,
                tree=tree,
                compiled_subdir=compiled_subdir,
                unwrap_single_wrapper=unwrap_single_wrapper,
                mode=mode,
            )
        if self.task_data.get("_cross_drive_trial") and self._subdir_sync_failures:
            raise RuntimeError("备用链接有子目录未能转存，保留原任务设置")

    def _preflight_trial_dirs(self, ctx, pattern, unwrap):
        """根目录写入前先核验后续子目录，执行时复用同一份清单。"""
        from app.services.drama_cross_progress import validate_trial_plan
        from app.services.drama_variety import excluded
        from app.services.media_parser import is_video_filename

        cache = self._trial_listings = {}
        queue = [(item, 0, ctx["savepath"]) for item in ctx["root_dirs"] if pattern.search(_get_name(item))]
        while queue:
            item, depth, parent = queue.pop()
            fid, name = _get_fid(item), _get_name(item)
            if not fid or fid in cache or excluded(name) or time.monotonic() >= self._run_deadline_mono:
                raise SkipTask("备用链接目录不明确或包含衍生内容，已停止试存")
            path = f"{parent}/{name}"
            items = self._fetch_share_items(pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], pdir_fid=fid)
            cache[fid] = items
            for raw in items:
                filename = _get_name(raw)
                if _is_dir(raw):
                    if depth < 3 and (unwrap or pattern.search(filename)):
                        queue.append((raw, depth + 1, path))
                elif is_video_filename(filename):
                    validate_trial_plan([DramaPlanItem(_get_fid(raw), None, filename, filename,
                                                       file_size=int(raw.get("size") or 0))], path)

    def _execute_prepare_share_context(self) -> dict[str, Any]:
        self._set_stage("validate_schedule")
        self._section("验证调度条件")
        if bool(self.task_data.get("schedule_prechecked")):
            self._line("已通过前置调度检查")
        else:
            skip_reason = evaluate_drama_schedule_skip_reason(self.task_data, line=self._line)
            if skip_reason:
                raise SkipTask(skip_reason)

        self._set_stage("share_parse")
        self._section("解析分享链接")
        pwd_id, passcode, extracted_pdir_fid, _ = self.adapter.extract_url(self.task_data.get("shareurl") or "")
        if not pwd_id:
            raise bad_request("TASK_SHAREURL_INVALID", "无法解析分享链接")
        resolved_pdir_fid = "" if extracted_pdir_fid is None else str(extracted_pdir_fid)
        self._line(f"pwd_id: {pwd_id}")
        self._line(f"pdir_fid: {resolved_pdir_fid}")

        self._set_stage("get_stoken")
        self._section("获取分享 token")
        perm_keywords = ("失效", "不存在", "无权限", "提取码", "封禁", "已取消", "删除", "违规", "404", "403")
        permanent_stoken_error: list[str] = []

        def _validate_stoken(resp: dict[str, Any]) -> RetryResult:
            st = ((resp or {}).get("data") or {}).get("stoken")
            if st:
                return RetryResult(value=resp, ok=True)
            msg = share_failure_message(resp or {}, "获取分享 token 失败")
            st_code = (resp or {}).get("status")
            if st_code in (400, 403, 404, "400", "403", "404") or any(kw in msg for kw in perm_keywords):
                permanent_stoken_error.append(msg)
                return RetryResult(value=resp, ok=True)
            return RetryResult(value=resp, ok=False, error_message=f"{msg} resp={summarize_payload(resp)}")

        token_response = self._retry(action="get_stoken", fn=lambda: self.adapter.get_stoken(pwd_id, passcode or ""), validate=_validate_stoken)
        if permanent_stoken_error:
            raise RuntimeError(permanent_stoken_error[0])
        stoken = ((token_response or {}).get("data") or {}).get("stoken")
        if not stoken:
            raise RuntimeError(str((token_response or {}).get("message") or "获取分享 token 失败"))
        self._share_title = str(((token_response or {}).get("data") or {}).get("title") or "").strip()
        self.task_data["_share_title"] = self._share_title
        self._line("OK: stoken 获取成功")
        self._run_deadline_mono = time.monotonic() + float(getattr(settings, "drama_task_max_run_seconds", 300.0) or 300.0)

        savepath = str(self.task_data.get("savepath") or "").rstrip("/")
        self._set_stage("ensure_dest_dir")
        self._section("准备保存目录")
        self._line(f"保存路径: {savepath}")
        normalized_savepath = re.sub(r"/{2,}", "/", f"/{savepath}")
        if hasattr(self.adapter, "savepath_fid") and isinstance(getattr(self.adapter, "savepath_fid"), dict):
            self.adapter.savepath_fid.clear()
            self.adapter.savepath_fid["/"] = "0"
        self.task_data["_savepath_deferred_missing"] = False
        dest_root_fid = self._try_get_dir_fid(savepath)
        if dest_root_fid:
            self._line(f"目标目录 fid: {dest_root_fid}")
            self._cache_adapter_savepath_fid(savepath, normalized_savepath, str(dest_root_fid))
        else:
            self.task_data["_savepath_deferred_missing"] = True
            self._line("目标目录尚不存在，将在实际有文件转存时按需创建")

        ignore_extension = bool(self.task_data.get("ignore_extension"))
        dest_listing = self._ls_dir(dest_root_fid) if dest_root_fid else {}
        dest_file_list = (((dest_listing or {}).get("data") or {}).get("list")) or []
        dest_dir_map: dict[str, str] = {}
        for raw in dest_file_list:
            name = _get_name(raw)
            if name and _is_dir(raw):
                fid = _get_fid(raw)
                if fid:
                    dest_dir_map[name] = fid

        self._set_stage("fetch_share_items")
        self._section("读取分享列表")
        share_items = self._fetch_share_items(pwd_id=str(pwd_id), stoken=str(stoken), pdir_fid=resolved_pdir_fid)
        self._line(f"分享列表项数: {len(share_items)}")
        return {
            "pwd_id": str(pwd_id),
            "stoken": str(stoken),
            "savepath": savepath,
            "dest_root_fid": dest_root_fid,
            "ignore_extension": ignore_extension,
            "dest_file_list": dest_file_list,
            "dest_dir_map": dest_dir_map,
            "share_items": share_items,
            "root_files": [raw for raw in share_items if not _is_dir(raw)],
            "root_dirs": [raw for raw in share_items if _is_dir(raw)],
        }

    def _cache_adapter_savepath_fid(self, savepath: str, normalized_savepath: str, dest_root_fid: str) -> None:
        try:
            if not hasattr(self.adapter, "savepath_fid") or not isinstance(getattr(self.adapter, "savepath_fid"), dict):
                setattr(self.adapter, "savepath_fid", {"/": "0"})
            self.adapter.savepath_fid[normalized_savepath] = dest_root_fid
            if str(savepath).strip() and savepath != normalized_savepath:
                self.adapter.savepath_fid[str(savepath)] = dest_root_fid
        except Exception as exc:
            logger.debug("写回 savepath_fid 缓存失败: %s", exc)

    def _execute_resolve_subdir_strategy(self, ctx: dict[str, Any]) -> tuple[Any, bool, str]:
        from app.core.net_safety import safe_compile_regex

        update_subdir = (self.task_data.get("update_subdir") or "").strip()
        extra = self.task_data.get("extra") or {}
        mode = str((extra.get("update_subdir_resave_mode") or "none")).strip()
        compiled_subdir = safe_compile_regex(update_subdir, max_length=512) if update_subdir else None

        media_exts = self._task_media_exts()
        has_root_media = any(os.path.splitext(_get_name(raw))[1].lower() in media_exts for raw in ctx["root_files"])
        selected_fids = self._selected_fid_set()
        unwrap_single_wrapper = False
        root_dirs = ctx["root_dirs"]
        savepath = ctx["savepath"]
        if selected_fids is None and compiled_subdir is None and root_dirs:
            if has_root_media:
                return _SeasonDirectories(), False, mode
            compiled_subdir = re.compile(r".*")
            if len(root_dirs) == 1:
                from app.services.monitor_organize.identify_normalizers import should_unwrap_single_wrapper_dir

                unwrap_single_wrapper = should_unwrap_single_wrapper_dir(_get_name(root_dirs[0]), savepath=savepath)
            if unwrap_single_wrapper:
                self._line(f"提示: 分享根目录无媒体文件且仅含单壳子目录「{_get_name(root_dirs[0])}」，自动递归转存子目录（脱壳直存至 {savepath or '/'}）")
            else:
                self._line(f"提示: 分享根目录无媒体文件且包含 {len(root_dirs)} 个子目录（未配置 update_subdir），自动递归转存子目录")
        if selected_fids is not None:
            compiled_subdir = None
        return compiled_subdir, unwrap_single_wrapper, mode

    @wash_scope
    def _execute_root_plan_and_rename(
        self,
        *,
        ctx: dict[str, Any],
        plan: list[DramaPlanItem],
        tree: Tree,
    ) -> str:
        savepath = ctx["savepath"]
        dest_root_fid = ctx["dest_root_fid"]
        if not dest_root_fid:
            dest_root_fid = self._ensure_dest_dir_fid(savepath)
            self._line(f"已创建目标目录 fid: {dest_root_fid}")
            normalized_savepath = re.sub(r"/{2,}", "/", f"/{savepath}")
            self._cache_adapter_savepath_fid(savepath, normalized_savepath, str(dest_root_fid))
        self.destinations.root.fid = dest_root_fid
        groups: dict[str, list[DramaPlanItem]] = {}
        for item in plan:
            groups.setdefault(item.target_season_dir, []).append(item)
        offset = 0
        for relative, batch in groups.items():
            if self.partial_reason == "quota_exhausted":
                self.missing_episodes.extend(item.target_name for item in batch)
                continue
            dest = self.destinations.folder(relative)
            if not dest.fid:
                dest.fid = self._ensure_dest_dir_fid(f"{savepath.rstrip('/')}/{relative}")
                self.destinations.root.dirs[relative] = dest.fid
                ctx["dest_dir_map"][relative] = dest.fid
            self._execute_root_batch(ctx, batch, tree, dest.fid, relative, offset)
            offset += len(batch)
        return str(dest_root_fid)

    def _filter_root_batch_by_gap_fill_slots(
        self, plan: list[DramaPlanItem], relative: str,
    ) -> tuple[list[DramaPlanItem], dict[int, tuple[int, int, str]]]:
        guard_fn = self.task_data.get("_gap_fill_file_guard")
        if not callable(guard_fn) or not plan:
            return plan, {}
        from app.services.drama_progress_index import extract_progress_entry_from_file

        extra_cfg = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        raw_target_sn = extra_cfg.get("target_season") or extra_cfg.get("season")
        default_sn = 1
        if raw_target_sn is not None and not isinstance(raw_target_sn, bool):
            try:
                parsed_sn = int(raw_target_sn)
                if parsed_sn > 0:
                    default_sn = parsed_sn
            except (TypeError, ValueError) as exc:
                logger.debug("filter_root_batch_by_gap_fill_slots ignore target_season=%r: %s", raw_target_sn, exc)
        savepath = str(self.task_data.get("savepath") or "").strip().rstrip("/")
        rel_clean = str(relative or "").strip().strip("/")
        full_ctx_path = f"{savepath}/{rel_clean}" if (savepath and rel_clean) else (savepath or rel_clean)

        kept: list[DramaPlanItem] = []
        locked_map: dict[int, tuple[int, int, str]] = {}
        from .season_subdir import explicit_season as _exp_sn, season_dir_number as _dir_sn

        for item in plan:
            fname = item.target_name or item.origin_name
            entry = extract_progress_entry_from_file(
                filename=fname,
                full_path=full_ctx_path,
                default_season=default_sn,
            )
            if not entry or entry.get("content_variant") != "main" or not entry.get("episode"):
                kept.append(item)
                continue
            resolved_sn = _exp_sn(fname)
            if resolved_sn is None:
                resolved_sn = _dir_sn(full_ctx_path)
            if resolved_sn is None:
                resolved_sn = _exp_sn(full_ctx_path)
            sn = int(resolved_sn if resolved_sn is not None else default_sn)
            ep = int(entry.get("episode") or 0)
            if sn <= 0 or ep <= 0:
                kept.append(item)
                continue
            g = guard_fn(sn, ep, item.origin_name, item.file_size) or {}
            if not g.get("allow_dispatch", True):
                self._line(f"SKIP: 常规追更主链 S{sn:02d}E{ep:02d} {g.get('reason') or '已由漏集补全锁定，跳过并发二次转存'} file={item.origin_name}")
                continue
            idx = len(kept)
            kept.append(item)
            did = str(g.get("dispatch_id") or "")
            if did:
                locked_map[idx] = (sn, ep, did)
        return kept, locked_map

    def _finish_gap_fill_locks(
        self,
        locked_map: dict[int, tuple[int, int, str]],
        *,
        saved_fids: list[str] | None,
        names: list[str] | None,
        outcome_override: str | None = None,
        error: str = "",
    ) -> None:
        finish_fn = self.task_data.get("_gap_fill_file_finish")
        if not callable(finish_fn) or not locked_map:
            return
        for idx, (sn, ep, did) in locked_map.items():
            if outcome_override is not None:
                finish_fn(sn, ep, did, outcome_override, "", "", error)
            else:
                sfid = str(saved_fids[idx] or "").strip() if saved_fids and idx < len(saved_fids) else ""
                fname = str(names[idx] or "") if names and idx < len(names) else ""
                finish_fn(sn, ep, did, "transferred" if sfid else "skipped", sfid, fname, "")

    @wash_scope
    def _execute_root_batch(
        self, ctx: dict[str, Any], plan: list[DramaPlanItem], tree: Tree,
        dest_root_fid: str, relative: str, offset: int,
    ) -> None:
        # Trials own a separate ledger. Replacement plans must prove the whole set before recycling.
        multi = len(plan) > 100 and not self.task_data.get("_cross_drive_trial")
        if multi and not any(item.replace_target is not None for item in plan):
            self._validated_save_inputs(plan, dest_root_fid)
            self._wash_plan.sources = {str(item.fid) for item in plan}
            any_saved = False
            empty_receipt_chunks = 0
            for start in range(0, len(plan), 100):
                if self.partial_reason == "quota_exhausted":
                    self.missing_episodes.extend(item.target_name for item in plan[start:])
                    break
                chunk_saved = self._execute_root_chunk(
                    ctx, plan[start:start + 100], tree, dest_root_fid, relative, offset + start,
                    keep_empty_positions=True,
                )
                if chunk_saved:
                    if any(str(x or "").strip() for x in chunk_saved):
                        any_saved = True
                    else:
                        empty_receipt_chunks += 1
            self._verified_receipts = self._wash_plan.proofs
            if not any_saved and empty_receipt_chunks > 0 and self.partial_reason != "quota_exhausted":
                raise RuntimeError("转存任务完成但未返回转存后 fid 列表")
            return
        self._execute_root_chunk(ctx, plan, tree, dest_root_fid, relative, offset)

    def _execute_root_chunk(self, ctx, plan, tree, dest_root_fid, relative, offset, *, keep_empty_positions=False):
        requested = len(plan)
        plan, locked_map = self._filter_root_batch_by_gap_fill_slots(plan, relative)
        if len(plan) != requested:
            self._wash_plan.complete = False
        if not plan:
            return []
        self._line_file_details([(item.origin_name, item.target_name) for item in plan])
        self._set_stage("save_file")
        self._section("执行转存")
        try:
            saved_fids = self._save_with_saved_fids(
                pwd_id=ctx["pwd_id"],
                stoken=ctx["stoken"],
                dest_root_fid=dest_root_fid,
                plan=plan, relative=relative, allow_rename_retry=True,
                keep_empty_positions=keep_empty_positions,
            )
            self._require_trial_landing(saved_fids, plan)
            if self._pending_rename:
                from app.services._parts_b7_fix3.receipts import verify_after_rename
                verify_after_rename(self, saved_fids, plan, dest_root_fid)
                self._record_landed_batch(saved_fids, plan, relative, renamed=True)
        except Exception as exc:
            self._finish_gap_fill_locks(locked_map, saved_fids=None, names=None, outcome_override="unknown", error=str(exc))
            raise
        self._finish_gap_fill_locks(
            locked_map,
            saved_fids=saved_fids,
            names=[item.target_name or item.origin_name for item in plan],
        )
        self._wash_plan.observe(saved_fids, len(plan), self._verified_receipts)
        if not any(saved_fids):
            return saved_fids
        self._mark_changed_dir(relative)
        handoff_rename = self._handoff_rename()
        limit = min(len(plan), len(saved_fids))
        normal_fids: list[str] = []
        normal_plan: list[DramaPlanItem] = []
        deferred_indices: set[int] = set()
        if not handoff_rename:
            self._set_stage("rename")
            self._section("重命名")
            for i in range(limit):
                item = plan[i]
                sfid = str(saved_fids[i] or "").strip()
                if not sfid:
                    continue
                if (
                    item.replace_target is not None
                    and item.origin_name != item.target_name
                    and self._would_collide_with_replace_target(
                        target_name=item.target_name,
                        dest_relative_path=relative,
                        replace_target=item.replace_target,
                    )
                ):
                    deferred_indices.add(i)
                else:
                    normal_fids.append(sfid)
                    normal_plan.append(item)
            if normal_plan and not self._pending_rename:
                self._rename_by_fids(saved_fids=normal_fids, plan=normal_plan, dest_root_fid=dest_root_fid)
        else:
            self._line("INFO: 保存目录归属活跃监控源（IngestOwnership），重命名与入库整理移交监控整理执行")

        for i in range(limit):
            if not saved_fids[i]:
                continue
            item = plan[i]
            saved_fid = str(saved_fids[i]).strip()
            eff_fid = self._renamed_fids_map.get(saved_fid, saved_fid)
            if self.task_data.get("_cross_drive_trial"):
                from app.services.drama_cross_drive import valid_saved_fid

                if not valid_saved_fid(eff_fid, item.fid):
                    raise RuntimeError("重命名后未得到有效文件标识")
            failed_rename = (item.origin_name != item.target_name and i not in deferred_indices
                             and saved_fid not in self._renamed_fids_map)
            final_name = item.origin_name if (handoff_rename or i in deferred_indices or failed_rename) else item.target_name
            self._record_final_history_entry(origin_name=item.origin_name, final_name=final_name, fid=eff_fid,
                                             relative_dir=relative, file_size=item.file_size)
            destination = self.destinations.folder(relative) if self.destinations.auto or self.coexist else None
            if item.ep_key:
                self._record_quality_saved_episode(item.ep_key, was_fallback=bool(item.quality_fallback))
            data = {
                "fid": eff_fid,
                "pdir_fid": str(dest_root_fid or ""),
                "file_name": item.origin_name,
                "file_name_re": final_name,
                "is_dir": False,
                "relative_dir": relative,
            }
            node = tree.create_node(f"{offset + i + 1}. {item.origin_name} -> {final_name}",
                                    f"item-{offset + i + 1}", parent="root", data=data)
            if (item.replace_target is not None and not failed_rename and not handoff_rename
                    and not self.task_data.get("_cross_drive_trial")):
                self._defer_upgrade(node, destination, item.target_name, item.ep_key, item.quality_label,
                                    item.replace_target, item.file_size)
            elif destination:
                destination.record_saved(final_name, eff_fid)
        self._wash_plan.persist_history(self)
        return saved_fids

    def _checkpoint_landed_batch(self, saved, plan, parent, relative):
        """A deferred replacement may span several provider calls. Never run its recycle hook here."""
        from app.services._parts_b7_fix3.receipts import LandingPending, verify_saved

        if not all(saved):
            return 0
        try:
            verify_saved(self, saved, plan, parent, relative, self._receipt_jobs)
        except LandingPending:
            # Preserve the normal whole-plan verification and quota handling.
            self._line("批次回执暂未全部落地，待整组核验")
            return 0
        self._record_landed_batch(saved, plan, relative)
        self.transfer_count += len(saved)
        return len(saved)

    def _record_landed_batch(self, saved, plan, relative, *, renamed=False):
        from app.services.drama_writer_scope import persist_batch_history

        start = len(self.saved_history_entries)
        for fid, item in zip(saved, plan):
            if fid:
                self._record_final_history_entry(origin_name=item.origin_name, fid=fid, relative_dir=relative,
                                                 final_name=item.target_name if renamed else item.origin_name,
                                                 file_size=item.file_size)
        if getattr(self, "_wash_plan", None):
            self._wash_plan.persist_history(self)
        else:
            persist_batch_history(self.task_data, self.saved_history_entries[start:])

    def _can_resave_source_folder(self, name: str) -> bool:
        if not self.destinations.auto:
            return True
        from .season_subdir import season_dir_number

        # A wrapper is not the destination when files are routed into seasons.
        return self.destinations.root.season is None and season_dir_number(name, self.destinations.template) is not None

    def _execute_sync_subdirs(
        self,
        *,
        ctx: dict[str, Any],
        tree: Tree,
        compiled_subdir: Any,
        unwrap_single_wrapper: bool,
        mode: str,
    ) -> None:
        self._set_stage("subdir_sync")
        self._section("子目录转存")
        subdir_file_pattern = self._compile_subdir_file_pattern()
        if subdir_file_pattern is not None:
            self._line(f"子目录内容过滤规则: {subdir_file_pattern.pattern}")
        if (self.coexist or getattr(self, "_start_anchor", None) or "_cross_drive_pairs" in self.task_data) and mode == "delete_then_resave":
            self._line("保留已有目录，只转存缺少的文件")
            mode = "none"
        delete_then_resave_paths: list[str] = []
        for raw in natsorted(ctx["share_items"], key=lambda x: _get_name(x)):
            if not _is_dir(raw):
                continue
            name = _get_name(raw)
            fid = _get_fid(raw)
            if not name or not fid or not compiled_subdir.search(name):
                if name and fid and not compiled_subdir.search(name):
                    self._share_walk_skipped_dirs = True
                continue
            if unwrap_single_wrapper:
                if mode == "delete_then_resave":
                    if not self._share_dir_has_eligible_media(
                        pwd_id=ctx["pwd_id"],
                        stoken=ctx["stoken"],
                        pdir_fid=fid,
                        file_pattern=subdir_file_pattern,
                        subdir_pattern=re.compile(r".*"),
                    ):
                        self._line(f"跳过重存: 分享子目录 {name} 未包含可转存媒体文件或读取失败，已保留本地旧目录")
                        continue
                    delete_then_resave_paths.append(ctx["savepath"] or "/")
                self._sync_share_dir(
                    pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], share_dir_fid=fid, share_dir_name=name,
                    dest_dir_fid=ctx["dest_root_fid"], dest_dir_name="", ignore_extension=ctx["ignore_extension"],
                    tree=tree, parent_node="root", depth=0, dest_relative_path="",
                    file_pattern=subdir_file_pattern, subdir_pattern=re.compile(r".*"),
                    dir_label=None, dir_node_id=None, bypass_library_dedup=(mode == "delete_then_resave"),
                )
                continue
            if mode == "delete_then_resave" and self._can_resave_source_folder(name):
                if not self._share_dir_has_eligible_media(
                    pwd_id=ctx["pwd_id"],
                    stoken=ctx["stoken"],
                    pdir_fid=fid,
                    file_pattern=subdir_file_pattern,
                    subdir_pattern=compiled_subdir,
                ):
                    self._line(f"跳过重存: 分享子目录 {name} 未包含可转存媒体文件或读取失败，已保留本地旧目录")
                    continue
                existing_dest_fid = ctx["dest_dir_map"].get(name)
                if existing_dest_fid:
                    from .upgrade_recovery import recycle_resave_dir
                    path = f"{ctx['savepath'].rstrip('/')}/{name}"
                    if not recycle_resave_dir(self, path, existing_dest_fid):
                        continue
                    self.destinations.root.dirs.pop(name, None)
                    self.destinations.folders.pop(name, None)
                delete_then_resave_paths.append(f"{ctx['savepath'].rstrip('/')}/{name}" if ctx["savepath"] else f"/{name}")
                self._sync_share_dir(
                    pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], share_dir_fid=fid, share_dir_name=name,
                    dest_dir_fid=None, dest_dir_name=name, ignore_extension=ctx["ignore_extension"],
                    tree=tree, parent_node="root", depth=0, dest_relative_path=name,
                    file_pattern=subdir_file_pattern, subdir_pattern=compiled_subdir,
                    dir_label=f"📁{name}（重存）", dir_node_id=f"dir-resave-{fid}", bypass_library_dedup=True,
                )
                continue
            existing_dest_fid = ctx["dest_dir_map"].get(name)
            self._sync_share_dir(
                pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], share_dir_fid=fid, share_dir_name=name,
                dest_dir_fid=existing_dest_fid, dest_dir_name=name, ignore_extension=ctx["ignore_extension"],
                tree=tree, parent_node="root", depth=0, dest_relative_path=name,
                file_pattern=subdir_file_pattern, subdir_pattern=compiled_subdir,
                dir_label=f"📁{name}（检查）" if existing_dest_fid else f"📁{name}",
                dir_node_id=f"dir-{'sync' if existing_dest_fid else 'new'}-{fid}",
            )
        if delete_then_resave_paths:
            try:
                from app.services.storage_mutation_bus import emit_simple_mutation

                emit_simple_mutation(
                    source="drama:delete_then_resave",
                    ops=["delete", "create"],
                    paths=delete_then_resave_paths,
                    account_id=int(self.task_data.get("_runtime_account_id") or 0),
                    account_name=str(self.task_data.get("_runtime_account_name") or self.task_data.get("account_name") or ""),
                    drive_type=str(self.task_data.get("_runtime_drive_type") or ""),
                    write_through_done=False,
                    rebuild_strm=True,
                    refresh_media=True,
                )
            except Exception as bus_exc:
                logger.debug("drama delete_then_resave mutation bus emit skipped: %s", bus_exc)
        if self._subdir_sync_failures:
            self._line(f"提示: 子目录转存存在 {self._subdir_sync_failures} 项失败，已跳过，下次运行将自动重试")
            if self.transfer_count == 0 and tree.size() <= 1:
                raise RuntimeError(f"子目录转存全部失败（失败 {self._subdir_sync_failures} 项，详见日志）")

    def _execute_finalize_tree(self, *, tree: Tree, had_root_plan: bool) -> Tree:
        effective_waiting_eps = self.quality_waiting_ep_keys - self.quality_saved_ep_keys
        self.quality_waiting_count = len(effective_waiting_eps)
        dest_deferred = (
            self.task_data.get("_savepath_deferred_missing") is True
            and not self.destinations.root.fid and self.transfer_count == 0
            and not had_root_plan and not self.partial_reason and not self._subdir_sync_failures
        )
        confirmed_zero_video = (
            not getattr(self, "_saw_share_video", False)
            and not getattr(self, "_share_walk_skipped_dirs", False)
            and self.transfer_count == 0
            and not had_root_plan
            and not self.partial_reason
            and not self._subdir_sync_failures
            and self.quality_waiting_count == 0
            and not self._selected_fid_set()
            and not self._allow_archives_for_task()
        )
        if tree.size() <= 1:
            if self.partial_reason == "quota_exhausted":
                empty_msg = f"空间/配额不足（quota_exhausted）：{self.partial_message or '已停止后续转存'}"
            elif self.quality_waiting_count > 0:
                empty_msg = f"已挂起 {self.quality_waiting_count} 项等待高画质"
            elif had_root_plan:
                empty_msg = "落点目录不可写/未创建"
            elif confirmed_zero_video:
                from app.services.share_preview_outcome import ZERO_VIDEO_EXEC_MESSAGE

                empty_msg = ZERO_VIDEO_EXEC_MESSAGE
            else:
                empty_msg = "无可转存文件"
            tree.create_node(empty_msg, "empty", parent="root")
            self._line(empty_msg)
        else:
            self._section("转存结果")
            self._line(f"本次新增文件数: {self.transfer_count}")
            if self.saved_history_entries:
                self._line_file_details(
                    [(str(e.get("origin_name") or ""), str(e.get("target_name") or "")) for e in self.saved_history_entries]
                )
        if self.partial_reason == "quota_exhausted" and self.missing_episodes:
            self._line(f"未转存缺失项（missing_episodes={len(self.missing_episodes)}）: {', '.join(self.missing_episodes[:20])}")
        from app.services.drama_quality_policy import prune_quality_state

        pruned_q_state = prune_quality_state(
            self.quality_state,
            saved_ep_keys=self.quality_saved_ep_keys,
            now_utc=self.quality_now_utc,
        )
        self.task_data["_savepath_deferred_missing"] = dest_deferred
        for attr, val in (
            ("_transfer_count", self.transfer_count),
            ("_dest_dir_deferred", dest_deferred),
            ("_saw_share_video", getattr(self, "_saw_share_video", False)),
            ("_confirmed_zero_video", confirmed_zero_video),
            ("_changed_relative_dirs", sorted(self.changed_relative_dirs)),
            ("_transferred_history_entries", list(self.saved_history_entries)),
            ("_partial_reason", self.partial_reason),
            ("_partial_message", self.partial_message),
            ("_missing_episodes", list(self.missing_episodes)),
            ("_risk_file_count", int(self.risk_file_count)),
            ("_risk_file_names", list(self.risk_file_names)),
            ("_quality_state", pruned_q_state),
            ("_quality_state_dirty", bool(self.quality_state_dirty or self.quality_saved_ep_keys)),
            ("_quality_waiting_count", int(self.quality_waiting_count)),
            ("_quality_waiting_ep_keys", sorted(effective_waiting_eps)),
            ("_quality_saved_ep_keys", sorted(self.quality_saved_ep_keys)),
            ("_quality_upgrade_count", int(self.quality_upgrade_count)),
            ("_quality_upgraded_details", list(self.quality_upgraded_details)),
        ):
            setattr(tree, attr, val)
        self._set_stage("end")
        return tree


class DramaRunOrchestrator:
    """v2.66.0 统一追剧执行编排器：收口 6 个追剧执行入口并统一 `keep_runtime_tree=True`、后置联动与封禁链接修复。"""

    ENTRYPOINTS: tuple[str, ...] = (
        "run_single",
        "run_all",
        "stream_run_single",
        "stream_run_all",
        "scheduled_run",
        "run_once",
    )

    @staticmethod
    def run_task_unified(
        db: Any,
        task: Any,
        *,
        entrypoint: str = "run_single",
        keep_runtime_tree: bool = True,
        repair_banned_after: bool = True,
        **kwargs: Any,
    ) -> Any:
        from app.extensions.runtime.task_executor import TaskExecutor

        # 全部追剧入口（含“运行一次”/run_all/stream_run_all）统一强制 keep_runtime_tree=True 以支撑后置联动与进度回写
        eff_keep = True if str(getattr(task, "task_type", "") or "") == "drama" else bool(keep_runtime_tree)
        # 手动运行（含批量）放行星期限制，定时调度仍严格遵守。
        if entrypoint in ("run_single", "stream_run_single", "run_once", "run_all", "stream_run_all"):
            kwargs.setdefault("bypass_runweek", True)
        exe = TaskExecutor(db).run_task(
            task,
            keep_runtime_tree=eff_keep,
            repair_banned_after=repair_banned_after,
            **kwargs,
        )
        setattr(exe, "_orchestrator_entrypoint", str(entrypoint or "run_single"))
        return exe

    @staticmethod
    def repair_or_autoupdate_links(
        db: Any,
        *,
        task_ids: list[int] | None = None,
        actor: Any = None,
        source: str = "auto",
    ) -> dict[str, Any]:
        """合并 `drama_share_repair` 与 `drama_share_autoupdate` 的统一自动换链/修复入口。"""
        from app.services.drama_share_repair import repair_banned_drama_tasks

        return repair_banned_drama_tasks(db, task_ids=task_ids, audit_actor=actor, audit_source=source)
