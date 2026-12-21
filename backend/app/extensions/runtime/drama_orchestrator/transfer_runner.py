"""v2.66.0: 追剧网盘适配器重试包装、目录列举/创建、容错转存与子目录递归同步。"""

from __future__ import annotations

import inspect
import logging
import os
import posixpath
import re
import time
from collections.abc import Iterator
from typing import Any, Callable, TypeVar

from natsort import natsorted
from treelib import Tree

from app.core.settings import settings
from app.extensions.adapters import quark_tasks
from app.extensions.adapters._parts_a1b.ownership import complete_rows, save_evidence, validate_receipt
from app.extensions.runtime.drama_orchestrator.common import (
    DramaPlanItem,
    _get_fid,
    _get_fid_token,
    _get_name,
    _has_file_extension,
    _is_archive_name,
    _is_dir,
    _is_video_name,
    _normalize_name,
    _validate_code_status,
)
from app.extensions.runtime.retry_utils import RetryResult, retry_call, summarize_payload
from app.services.media_parser import extract_existing_dest_episodes
from .post_hooks_upgrade import wash_scope

logger = logging.getLogger(__name__)
T = TypeVar("T")


class DramaTransferRunnerMixin:
    def _retry(
        self,
        *,
        action: str,
        fn: Callable[[], T],
        validate: Callable[[T], RetryResult] | None = None,
    ) -> T:
        return retry_call(
            action=action,
            fn=fn,
            validate=validate,
            attempts=int(getattr(settings, "drama_runtime_retry_max_attempts", 3) or 3),
            backoff_seconds=float(getattr(settings, "drama_runtime_retry_backoff_seconds", 1.0) or 1.0),
            max_backoff_seconds=float(getattr(settings, "drama_runtime_retry_max_backoff_seconds", 8.0) or 8.0),
            jitter_ratio=float(getattr(settings, "drama_runtime_retry_jitter_ratio", 0.2) or 0.2),
            emit=self._line,
            log=logger,
        )

    def _ls_dir(self, pdir_fid: str) -> dict[str, Any]:
        listing = self._retry(
            action="ls_dir",
            fn=lambda: self.adapter.ls_dir(pdir_fid, max_items=0) or {},
            validate=lambda r: _validate_code_status("ls_dir", r),
        )
        self._record_risk_files_from_payload(listing)
        return listing

    def _mkdir(self, savepath: str) -> dict[str, Any]:
        from app.services.drama_writer_scope import validate_remote_write
        validate_remote_write()
        return self._retry(
            action="mkdir",
            fn=lambda: self.adapter.mkdir(savepath),
            validate=lambda r: _validate_code_status("mkdir", r),
        )

    def _query_task(self, job_id: str) -> dict[str, Any]:
        def validate(response):
            self._check_trial_conflict(response)
            if isinstance(response, dict) and self._is_quota_or_space_error(response, response.get("message")):
                return RetryResult(value=response, ok=True)
            return _validate_code_status("query_task", response)

        return self._retry(
            action="query_task",
            fn=lambda: self.adapter.query_task(str(job_id)) or {},
            validate=validate,
        )

    def _try_get_dir_fid(self, dir_path: str) -> str | None:
        fids = self._retry(action="get_fids", fn=lambda: self.adapter.get_fids([dir_path]) or [])
        for item in fids:
            if (item.get("file_path") or item.get("path")) == dir_path and item.get("fid"):
                return str(item["fid"])
        if fids and fids[0].get("fid"):
            return str(fids[0]["fid"])
        return None

    def _ensure_dest_dir_fid(self, savepath: str) -> str:
        existing = self._try_get_dir_fid(savepath)
        if existing:
            return existing
        response = self._mkdir(savepath)
        if not response:
            raise RuntimeError("创建目录失败")
        created = self._try_get_dir_fid(savepath)
        if created:
            return created
        raise RuntimeError("创建目录失败")

    def _create_dest_subdir_fid(self, relative_path: str) -> str | None:
        """在保存目录下创建（或获取）子目录 fid，用于首次转存时按规则过滤子目录内容"""
        savepath = str(self.task_data.get("savepath") or "").rstrip("/")
        relative = self._normalize_relative_dir(relative_path)
        raw_path = f"/{savepath}/{relative}" if relative else f"/{savepath}"
        full_path = re.sub(r"/{2,}", "/", raw_path).rstrip("/") or "/"
        try:
            return self._ensure_dest_dir_fid(full_path)
        except Exception as exc:
            self._line(f"FAIL: 创建目录失败 {full_path} err={str(exc).strip() or type(exc).__name__}")
            return None

    def _list_dest_names(self, dest_fid: str, ignore_extension: bool) -> set[str]:
        listing = self._ls_dir(dest_fid)
        raw_items = (((listing or {}).get("data") or {}).get("list")) or []
        names: set[str] = set()
        for raw in raw_items:
            if _is_dir(raw):
                continue
            name = _get_name(raw)
            if not name:
                continue
            names.add(_normalize_name(name, ignore_extension))
        return names

    def _plan_transfer(self, *, share_files, dest_file_list):
        plan = super()._plan_transfer(share_files=share_files, dest_file_list=dest_file_list)
        operation = self.task_data.get("_trial_operation")
        if operation is not None:
            # 根计划随后还会按目标季目录分组，先保留全部源文件，不能只对账第一组。
            operation["remaining_sources"] = {str(item.fid): item.origin_name for item in plan}
        return plan

    def _fetch_share_items(self, *, pwd_id: str, stoken: str, pdir_fid: str) -> list[dict[str, Any]]:
        if pdir_fid in getattr(self, "_trial_listings", {}):
            return self._trial_listings[pdir_fid]

        def _validate(detail: dict[str, Any]) -> RetryResult:
            if not isinstance(detail, dict):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail invalid response: {summarize_payload(detail)}")
            status = detail.get("status")
            if status is not None and status not in (200, "200"):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail status={status} message={detail.get('message') or ''} resp={summarize_payload(detail)}")
            code = detail.get("code")
            if code is not None and code not in (0, "0"):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail code={code} message={detail.get('message') or ''} resp={summarize_payload(detail)}")
            if complete_rows(detail) is None:
                return RetryResult(value=detail, ok=False, error_message="分享文件列表不完整，已停止本次转存")
            return RetryResult(value=detail, ok=True)

        detail = self._retry(action="get_detail", fn=lambda: self.adapter.get_detail(pwd_id, stoken, pdir_fid or ""), validate=_validate)
        self._record_risk_files_from_payload(detail)
        items = (((detail or {}).get("data") or {}).get("list")) or []
        operation = self.task_data.get("_trial_operation")
        if operation is not None and hasattr(self, "_trial_listings"):
            # 子目录预检在根目录首写前完成。逐目录应用过滤规则后再移除未入选项。
            operation["remaining_sources"].update(
                (str(_get_fid(item)), _get_name(item)) for item in items
                if not _is_dir(item) and _is_video_name(_get_name(item))
            )
        if any(not _is_dir(item) and _get_fid(item) and _is_video_name(_get_name(item)) for item in items):
            self._saw_share_video = True
        return items

    def _list_dest_dir_map(self, dest_fid: str) -> dict[str, str]:
        listing = self._ls_dir(dest_fid)
        raw_items = (((listing or {}).get("data") or {}).get("list")) or []
        result: dict[str, str] = {}
        for raw in raw_items:
            if not _is_dir(raw):
                continue
            name = _get_name(raw)
            fid = _get_fid(raw)
            if name and fid:
                result[name] = fid
        return result

    def _save_items(
        self,
        *,
        pwd_id: str,
        stoken: str,
        to_pdir_fid: str,
        items: list[dict[str, Any]],
        target_names: dict[str, str] | None = None,
        relative: str = "",
    ) -> list[str]:
        from app.services.drama_cross_progress import fingerprints
        plan: list[DramaPlanItem] = []
        positions: list[int] = []
        all_dirs = True
        for index, raw in enumerate(items):
            fid = str(_get_fid(raw)).strip()
            token = _get_fid_token(raw)
            name = _get_name(raw)
            if not _is_dir(raw):
                all_dirs = False
            if not fid or not token:
                if len(items) == 1:
                    raise RuntimeError("分享文件缺少转存凭据，无法转存")
                continue
            positions.append(index)
            target_name = str((target_names or {}).get(fid) or name)
            plan.append(DramaPlanItem(
                fid=fid, fid_token=str(token), origin_name=str(name), target_name=target_name,
                file_size=int(raw.get("size") or 0), fingerprints=fingerprints(raw),
            ))
        if not plan:
            raise RuntimeError("分享文件缺少转存凭据，无法转存")
        saved_fids = self._save_with_saved_fids(
            pwd_id=pwd_id,
            stoken=stoken,
            dest_root_fid=to_pdir_fid,
            plan=plan,
            allow_empty_result=all_dirs, relative=relative,
        )
        self._require_trial_landing(saved_fids, plan)
        if len(plan) != len(items):
            # 无凭据的条目保留空位，不能将后续返回的编号错配给前一集。
            aligned = [""] * len(items)
            for index, saved_fid in zip(positions, saved_fids):
                aligned[index] = saved_fid
            return aligned
        return saved_fids

    def _save_items_tolerant(
        self,
        *,
        pwd_id: str,
        stoken: str,
        to_pdir_fid: str,
        items: list[dict[str, Any]],
        context: str,
        target_names: dict[str, str] | None = None,
        relative: str = "",
    ) -> bool:
        """子目录同步中的容错转存：失败按文件计数，不中断后续批次。"""
        self._last_saved_fids: list[str] = []
        try:
            self._last_saved_fids = self._save_items(
                pwd_id=pwd_id, stoken=stoken, to_pdir_fid=to_pdir_fid,
                items=items, target_names=target_names, relative=relative,
            ) or []
            return True
        except Exception as exc:
            if self.task_data.get("_cross_drive_trial"):
                raise
            self._subdir_sync_failures += len(items)
            self._line(f"FAIL: 转存失败 {context} err={str(exc).strip() or type(exc).__name__}")
            return False

    def _check_trial_conflict(self, response):
        if not self.task_data.get("_cross_drive_trial") or not isinstance(response, dict):
            return
        if quark_tasks.error_code(response) == "410004":
            operation = self.task_data.get("_trial_operation")
            if operation is not None:
                operation["conflict_code"] = "410004"
            raise RuntimeError("同名文件已存在，不能确认本次转存成功")

    def _call_save_file(
        self,
        *,
        fid_list: list[str], fid_token_list: list[str], to_pdir_fid: str,
        pwd_id: str, stoken: str, file_names: list[str], plan=(),
    ) -> dict[str, Any]:
        from app.services.drama_cross_progress import transfer_timeout
        from app.services.drama_writer_scope import validate_remote_write

        try:
            params = inspect.signature(self.adapter.save_file).parameters
        except (ValueError, TypeError):
            params = {}
        kwargs = {"file_names": file_names} if "file_names" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()) else {}
        try:
            validate_remote_write()
            with save_evidence(self.adapter, to_pdir_fid, plan):
                if self.task_data.get("_trial_operation") is not None and self.task_data.get("_cross_drive_trial"):
                    self.task_data["_persist_trial"]()
                result = self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, **kwargs)
        except Exception as exc:
            if transfer_timeout(exc):
                raise TimeoutError("网盘转存超时") from exc
            raise
        self._check_trial_conflict(result)
        if transfer_timeout(result):
            raise TimeoutError("网盘转存超时")
        return result

    def _extract_saved_fids(self, *, save_file_return, query_task_return):
        data = (save_file_return or {}).get("data") or {}
        drive = getattr(self.adapter, "DRIVE_TYPE", "")
        if drive == "quark":
            receipt = query_task_return.get("data") if query_task_return is not None else data
            return quark_tasks.saved_fids(receipt), "夸克转存回执"
        if data.get("_sync"):
            return validate_receipt(data.get("save_as_top_fids", []), native=bool(drive)), "同步回执"
        qdata = (query_task_return or {}).get("data") or {}
        saved = qdata.get("save_as") if isinstance(qdata, dict) else None
        if not isinstance(saved, dict):
            return [], "缺少转存回执"
        values = saved.get("save_as_select_top_fids") if drive == "uc" else None
        return validate_receipt(values if values is not None else saved.get("save_as_top_fids", []), native=bool(drive)), "异步回执"

    def _verify_saved_files(
        self, saved_fids: list[str], plan: list[DramaPlanItem], dest_fid: str, relative: str,
    ) -> None:
        from app.services._parts_b7_fix3.receipts import verify_saved
        self._verified_receipts = {}
        self._verified_receipts = verify_saved(self, saved_fids, plan, dest_fid, relative,
                                               getattr(self, "_receipt_jobs", {}))

    def _verify_saved_size(self, row: dict[str, Any], expected: int) -> None:
        size = self._coerce_quality_file_size(row.get("size", row.get("file_size")))
        if expected > 0 and size != expected:
            raise RuntimeError("转存文件大小与源文件不符，无法确认保存结果")

    def _validated_save_inputs(self, plan, dest_root_fid):
        fid_list = [item.fid for item in plan]
        trial = self.task_data.get("_cross_drive_trial")
        if trial and str(dest_root_fid or "").strip().lower() in {"", "/", "0", "root", "-1", "-11"}:
            raise RuntimeError("没有找到备用账号的保存目录")
        fid_token_list = [item.fid_token or "" for item in plan]
        file_names = [item.origin_name for item in plan]
        if any(not token for token in fid_token_list):
            raise RuntimeError("分享列表缺少 fid_token，无法转存")

        return fid_list, trial, fid_token_list, file_names

    def _record_quota_stop(self, remaining, message):
        self.partial_reason, self.partial_message = "quota_exhausted", message
        for item in remaining:
            label = str(item.target_name or item.origin_name or "").strip()
            if label and label not in self.missing_episodes:
                self.missing_episodes.append(label)
        self._line(f"WARN: 空间/配额不足，保留已转存文件，未转存 {len(remaining)} 项")
        return True

    def _require_trial_landing(self, saved, plan):
        if self.task_data.get("_cross_drive_trial") and (
                len(self._verified_receipts) != len(plan) or set(saved) != self._verified_receipts.keys()):
            raise TimeoutError("备用盘转存尚未确认落盘，等待对账")

    def _save_with_saved_fids(
        self,
        *,
        pwd_id: str,
        stoken: str,
        dest_root_fid: str,
        plan: list[DramaPlanItem],
        allow_empty_result: bool = False,
        relative: str = "",
        allow_rename_retry: bool = False,
    ) -> list[str]:
        from app.extensions.adapters._parts_a1b.native_pages import task_matches
        from app.services.drama_cross_progress import confirm_trial_batch, record_trial_batch, record_trial_plan

        self._verified_receipts, self._receipt_jobs, self._pending_rename = {}, {}, False
        fid_list, trial, fid_token_list, file_names = self._validated_save_inputs(plan, dest_root_fid)
        operation = self.task_data.get("_trial_operation") if trial else None
        existing = set()
        if operation is not None:
            offset = record_trial_plan(operation, dest_root_fid, plan, relative)

        drive_type = str(getattr(self.adapter, "DRIVE_TYPE", "") or "")
        actual_save_fid = str(dest_root_fid)
        share_folder_fid = None
        if drive_type == "uc" and hasattr(self.adapter, "get_or_create_share_folder") and hasattr(self.adapter, "move_files_to_target"):
            share_folder_fid = self.adapter.get_or_create_share_folder()
            if share_folder_fid:
                actual_save_fid = str(share_folder_fid)
                self._line("使用中转目录: 来自：分享")
            else:
                self._line("获取中转目录失败，直接转存到目标目录")

        saved_fids: list[str] = []
        err_msg: str | None = None
        quota_hit = False
        already_exists = False
        idx = checkpointed = 0
        while idx < len(fid_list):
            batch_start = idx
            batch_fids = fid_list[idx : idx + 100]
            batch_tokens = fid_token_list[idx : idx + 100]
            batch_names = file_names[idx : idx + 100]
            idx += 100

            if operation is not None:
                existing = record_trial_batch(operation, self.adapter, dest_root_fid, offset + batch_start, len(batch_fids))
            save_ret = self._call_save_file(
                plan=plan[batch_start:idx], fid_list=batch_fids, fid_token_list=batch_tokens,
                to_pdir_fid=actual_save_fid, pwd_id=str(pwd_id), stoken=str(stoken), file_names=batch_names,
            ) or {}
            save_code = save_ret.get("code")
            if save_code is not None and str(save_code).strip() == "410004":
                # Q2: 410004 文件已存在，按静默成功处理
                if any(getattr(item, "replace_target", None) is not None for item in plan[batch_start:idx]):
                    raise RuntimeError("同名文件已存在，无法确认本次洗版转存，已保留旧文件")
                self._line("提示: 夸克返回 410004（文件已存在），按已存在静默继续")
                already_exists = True
                saved_fids.extend([""] * len(batch_names))
                continue
            if (save_code not in (0, "0", None)) or (save_ret.get("status") not in (200, "200", None)):
                err_msg = str(save_ret.get("message") or "转存失败")
                if self._is_quota_or_space_error(save_ret, err_msg):
                    quota_hit = self._record_quota_stop(plan[batch_start:], err_msg)
                break

            qret = None
            save_data = save_ret.get("data")
            if not isinstance(save_data, dict) or (drive_type == "quark" and (
                quark_tasks.error_code(save_ret) or not (save_data or quark_tasks.task_id(save_ret))
            )):
                raise TimeoutError("网盘转存回执不完整，无法确认保存结果")
            is_sync_save = bool((save_data and save_data.get("_sync")) or save_ret.get("_sync"))
            job_id = str(save_data.get("task_id") or save_data.get("taskId")
                         or save_ret.get("task_id") or save_ret.get("taskId") or "").strip()
            if not task_matches(save_ret, job_id) or (drive_type in {"quark", "uc"} and not is_sync_save and not job_id):
                raise TimeoutError("转存任务编号缺失或冲突")
            if job_id and not is_sync_save:
                self._line(f"转存任务 id: {job_id}")
                if operation is not None:
                    operation["batch_states"][-1] = "dispatched"
                    operation.setdefault("job_ids", []).append(job_id)
                    operation.setdefault("job_batches", []).append(operation["batches"] - 1)
                    self.task_data["_persist_trial"]()
                try:
                    qret = self._query_task(str(job_id))
                except Exception as exc:
                    if trial:
                        raise TimeoutError("无法确认备用盘异步转存结果") from exc
                    raise
                if not task_matches(qret, job_id):
                    raise TimeoutError("转存回执与原任务编号不符")
                query_data = qret.get("data")
                status = query_data.get("status") if isinstance(query_data, dict) else None
                detail = query_data.get("message") if isinstance(query_data, dict) else None
                message = str(detail or qret.get("message") or "转存任务失败")
                if status not in (2, "2") and self._is_quota_or_space_error(qret, message):
                    quota_hit = self._record_quota_stop(plan[batch_start:], message)
                    break
                if drive_type == "quark":
                    status = quark_tasks.task_status(query_data)
                    if quark_tasks.error_code(qret) or status is None:
                        raise TimeoutError("夸克异步任务回执不完整，无法确认保存结果")
                if drive_type in {"uc", "xunlei"} and (qret.get("code") not in (0, "0") or status not in (2, "2")):
                    raise TimeoutError("网盘未确认转存任务成功，已停止后续操作")
                if trial and status in (None, 0, 1, "0", "1"):
                    raise TimeoutError("备用盘仍在处理转存任务")
                if status not in (2, "2", None):
                    err_msg = message
                    break

            batch_saved, _ = self._extract_saved_fids(save_file_return=save_ret, query_task_return=qret)
            self._receipt_jobs.update(dict.fromkeys(batch_saved, job_id))
            if trial:
                confirm_trial_batch(operation, batch_saved, len(batch_names), fid_list, existing)
                if operation is not None and not share_folder_fid:
                    self.task_data["_persist_trial"]()
            # 短回执无法判断缺的是哪一集。仅保留逐项对齐的批次，避免后批回执前移。
            if len(batch_saved) != len(batch_fids):
                self._line(f"提示: 本批回执数 {len(batch_saved)} 与计划数 {len(batch_fids)} 不符，跳过本批后处理")
                batch_saved = [""] * len(batch_fids)
            wash = getattr(self, "_wash_plan", None)
            sources = getattr(wash, "sources", set()) | set(fid_list)
            validate_receipt(batch_saved, set(saved_fids) | getattr(wash, "proofs", {}).keys(), sources, native=bool(drive_type))
            saved_fids.extend(batch_saved)
            if (idx < len(plan) and not trial and not share_folder_fid and not allow_empty_result
                    and hasattr(self, "_checkpoint_landed_batch")):
                checkpointed += self._checkpoint_landed_batch(batch_saved, plan[batch_start:idx], dest_root_fid, relative)

        if err_msg and not quota_hit:
            raise RuntimeError(err_msg)
        matched_total = sum(1 for fid in saved_fids if str(fid or "").strip())
        if matched_total <= 0:
            if quota_hit or already_exists:
                return []
            if allow_empty_result:
                self._line("提示: 转存任务完成但未返回转存后 fid 列表，当前按目录转存兜底继续")
                return []
            raise RuntimeError("转存任务完成但未返回转存后 fid 列表")

        if share_folder_fid and drive_type == "uc":
            self._set_stage("move_files")
            self._section("移动到目标目录")
            move_fids = [fid for fid in saved_fids if str(fid or "").strip()]
            self._line(f"移动文件数: {len(move_fids)}")
            from app.services.drama_writer_scope import validate_remote_write
            validate_remote_write()
            move_ret = self.adapter.move_files_to_target(move_fids, str(dest_root_fid)) or {}
            if move_ret.get("code") not in (0, "0"):
                raise RuntimeError(str(move_ret.get("message") or "移动失败"))

            if operation is not None:
                self.task_data["_persist_trial"]()

        if not allow_empty_result or trial:
            from app.services._parts_b7_fix3.receipts import verify_transferred
            if not verify_transferred(self, saved_fids, plan, dest_root_fid, relative,
                                      quota_hit=quota_hit, trial=trial, allow_rename_retry=allow_rename_retry):
                return saved_fids
            if not trial and self._verified_receipts and hasattr(self, "_record_landed_batch"):
                self._record_landed_batch(saved_fids, plan, relative)
        if matched_total != len(plan):
            self._line(f"提示: 已识别转存结果 {matched_total}/{len(plan)}，未识别项将跳过按 fid 后处理")
        self.transfer_count += matched_total - checkpointed
        return saved_fids

    @wash_scope
    def _sync_share_dir(
        self,
        *,
        pwd_id: str,
        stoken: str,
        share_dir_fid: str,
        share_dir_name: str,
        dest_dir_fid: str | None,
        dest_dir_name: str,
        ignore_extension: bool,
        tree: Tree,
        parent_node: str,
        depth: int,
        dest_relative_path: str,
        file_pattern: re.Pattern[str] | None = None,
        subdir_pattern: re.Pattern[str] | None = None,
        dir_label: str | None = None,
        dir_node_id: str | None = None,
        bypass_library_dedup: bool = False,
        share_relative_path: str = "",
    ) -> None:
        if depth > 3:
            return
        cur_share_rel = str(share_relative_path or share_dir_name or "").strip("/")
        clean_share_title = str(getattr(self, "_share_title", "") or "").replace("\\", "/").replace("/", " ").strip()
        if clean_share_title:
            if not cur_share_rel:
                effective_share_parent = clean_share_title
            else:
                first_seg = cur_share_rel.split("/", 1)[0].strip()
                effective_share_parent = (
                    cur_share_rel
                    if first_seg.lower() == clean_share_title.lower()
                    else f"{clean_share_title}/{cur_share_rel}"
                )
        else:
            effective_share_parent = cur_share_rel
        share_ctx_hint = str(self.task_data.get("taskname") or "")
        # R2-132: 防止子目录全失败/网络卡死导致任务挂住 >10 分钟不落执行记录
        deadline_mono = getattr(self, "_run_deadline_mono", None)
        if deadline_mono is not None and time.monotonic() > float(deadline_mono):
            raise RuntimeError("子目录转存超时（已达单次执行上限），已提前中止并记录执行结果")
        if self._subdir_sync_failures >= 10 and self.transfer_count == 0:
            raise RuntimeError(f"子目录转存连续失败 {self._subdir_sync_failures} 项且 0 成功，已触发熔断中止")
        from .destinations import DramaDestinations

        if self.destinations is None:
            self.destinations = DramaDestinations(self.task_data, [], self._ls_dir)
            if dest_dir_fid and (self.destinations.auto or self.coexist):
                if dest_relative_path:
                    self.destinations.root.dirs[dest_relative_path] = dest_dir_fid
                else:
                    items = (self._ls_dir(dest_dir_fid).get("data") or {}).get("list") or []
                    self.destinations = DramaDestinations(self.task_data, items, self._ls_dir)
                    self.destinations.root.fid = dest_dir_fid
        allow_archives = self._allow_archives_for_task()
        share_items = self._fetch_share_items(pwd_id=pwd_id, stoken=stoken, pdir_fid=share_dir_fid)
        use_routing = self.destinations.auto or self.coexist
        dest_dir_map = self._list_dest_dir_map(dest_dir_fid) if dest_dir_fid and not use_routing else {}
        dest_file_names = self._list_dest_names(dest_dir_fid, ignore_extension) if dest_dir_fid and not use_routing else set()
        rename_cfg = self._build_subdir_rename_config()
        sibling_video_names, subdir_summary = self._build_dir_parse_summary(share_items, effective_share_parent)

        cur_node_id = parent_node
        dir_node_attached = dir_node_id is None

        def _ensure_dir_node() -> str:
            nonlocal cur_node_id, dir_node_attached
            if not dir_node_attached and dir_node_id is not None:
                if not tree.contains(dir_node_id):
                    tree.create_node(dir_label or f"📁{dest_dir_name}", dir_node_id, parent=parent_node)
                cur_node_id = dir_node_id
                dir_node_attached = True
            return cur_node_id

        sorted_items = natsorted(share_items, key=lambda x: _get_name(x))
        dir_raws, staged_files = self._sync_share_dir_stage_items(
            sorted_items=sorted_items,
            share_dir_name=share_dir_name,
            effective_share_parent=effective_share_parent,
            share_ctx_hint=share_ctx_hint,
            dest_file_names=dest_file_names,
            ignore_extension=ignore_extension,
            allow_archives=allow_archives,
            file_pattern=file_pattern,
            rename_cfg=rename_cfg,
            sibling_video_names=sibling_video_names,
            subdir_summary=subdir_summary,
            bypass_library_dedup=bypass_library_dedup,
            dest_relative_path=cur_share_rel if self.destinations.auto else dest_relative_path,
        )
        groups = {}
        for entry in staged_files:
            groups.setdefault(entry["destination"], []).append(entry)
        operation = self.task_data.get("_trial_operation")
        if operation is not None:
            remaining = operation["remaining_sources"]
            for raw in share_items:
                remaining.pop(str(_get_fid(raw)), None)
            remaining.update((str(entry["fid"]), entry["name"]) for entry in staged_files)
        for dest, entries in groups.items():
            selected_files = self._select_best_quality_entries(
                entries, label_fn=lambda e: f"{share_dir_name}/{e['name']}",
            )
            current_fid = self._sync_share_dir_commit_files(
                selected_files=selected_files, pwd_id=pwd_id, stoken=stoken, share_dir_name=share_dir_name,
                effective_share_parent=effective_share_parent, share_ctx_hint=share_ctx_hint,
                cur_dest_fid=dest.fid if dest else dest_dir_fid, dest_dir_name=dest_dir_name,
                dest_relative_path=dest.relative if dest else dest_relative_path,
                dest_file_names={_normalize_name(n, ignore_extension) for n in dest.names} if dest else dest_file_names,
                ignore_extension=ignore_extension, tree=tree, ensure_dir_node=_ensure_dir_node,
            )
            if operation is not None and not self.partial_reason and not self._subdir_sync_failures:
                # 正常完成时清除被质量、去重或槽位规则过滤掉的候选。
                for entry in entries:
                    remaining.pop(str(entry["fid"]), None)
            if dest and current_fid:
                dest.fid = current_fid
                if dest.relative:
                    self.destinations.root.dirs[dest.relative] = current_fid

        for raw in dir_raws:
            name = _get_name(raw)
            fid = _get_fid(raw)
            if subdir_pattern and not subdir_pattern.search(name):
                self._line(f"跳过: 子目录未命中 update_subdir {share_dir_name}/{name}")
                continue
            existing_dest_fid = dest_dir_map.get(name)
            child_relative = self._join_relative_dir(dest_relative_path, name)
            child_node_id = f"dir-{'exist' if existing_dest_fid else 'new'}-{dest_dir_name}-{fid}"
            self._sync_share_dir(
                pwd_id=pwd_id,
                stoken=stoken,
                share_dir_fid=fid,
                share_dir_name=name,
                dest_dir_fid=existing_dest_fid,
                dest_dir_name=name,
                ignore_extension=ignore_extension,
                tree=tree,
                parent_node=cur_node_id if dir_node_attached else parent_node,
                depth=depth + 1,
                dest_relative_path=child_relative,
                file_pattern=file_pattern,
                subdir_pattern=subdir_pattern,
                dir_label=f"📁{name}",
                dir_node_id=child_node_id,
                bypass_library_dedup=bypass_library_dedup,
                share_relative_path=self._join_relative_dir(cur_share_rel, name),
            )


    def _filter_subdir_chunk_by_gap_fill_slots(
        self, chunk: list[dict[str, Any]], parent_path: str,
    ) -> tuple[list[dict[str, Any]], dict[int, tuple[int, int, str]]]:
        guard_fn = self.task_data.get("_gap_fill_file_guard")
        if not callable(guard_fn) or not chunk:
            return chunk, {}
        from app.services.drama_progress_index import extract_progress_entry_from_file

        kept: list[dict[str, Any]] = []
        locked_map: dict[int, tuple[int, int, str]] = {}
        for entry in chunk:
            name = str(entry.get("target_name") or entry.get("name") or "")
            parsed = extract_progress_entry_from_file(filename=name, full_path=parent_path)
            if not parsed or parsed.get("content_variant") != "main" or not parsed.get("episode"):
                kept.append(entry)
                continue
            sn, ep = int(parsed.get("season") or 1), int(parsed.get("episode") or 0)
            if sn <= 0 or ep <= 0:
                kept.append(entry)
                continue
            raw_size = entry.get("raw", {}).get("size") if isinstance(entry.get("raw"), dict) else None
            g = guard_fn(sn, ep, str(entry.get("name") or ""), raw_size) or {}
            if not g.get("allow_dispatch", True):
                self._line(f"SKIP: 常规追更子目录 S{sn:02d}E{ep:02d} {g.get('reason') or '已由漏集补全锁定，跳过并发二次转存'} file={entry.get('name')}")
                continue
            idx = len(kept)
            kept.append(entry)
            did = str(g.get("dispatch_id") or "")
            if did:
                locked_map[idx] = (sn, ep, did)
        return kept, locked_map

    def _ready_subdir_chunks(
        self, selected_files: list[dict[str, Any]], dest_file_names: set[str], ignore_extension: bool,
        share_dir_name: str, effective_share_parent: str, share_ctx_hint: str,
    ) -> Iterator[list[dict[str, Any]]]:
        # 共存和洗版需要看到上一个文件落地、改名、替换后的目录状态。
        serial = self.coexist or any(
            e["q_decision"] is not None and e["q_decision"].action == "upgrade_replace" for e in selected_files
        )
        ready_entries: list[dict[str, Any]] = []
        reserved: set[str] = set()
        for entry in selected_files:
            name, target = entry["name"], entry["target_name"]
            decision = entry["q_decision"]
            origin_key = _normalize_name(name, ignore_extension)
            target_key = _normalize_name(target, ignore_extension)
            if self.coexist:
                if entry["destination"].contains_version(name, target):
                    continue
            else:
                upgrade = decision is not None and decision.action == "upgrade_replace" and decision.replace_target is not None
                if origin_key in dest_file_names or (not upgrade and target_key in dest_file_names):
                    continue
                if origin_key in reserved or target_key in reserved:
                    continue
            if not self._commit_quality_decision(
                decision, origin_name=name, file_size=entry["raw"].get("size"),
                context_label=f"{share_dir_name}/{name}", parent_path=effective_share_parent, context_hint=share_ctx_hint,
            ):
                continue
            if serial:
                yield [entry]
                continue
            ready_entries.append(entry)
            reserved.update((origin_key, target_key))
        for start in range(0, len(ready_entries), 50):
            yield ready_entries[start:start + 50]

    @wash_scope
    def _sync_share_dir_commit_files(
        self,
        *,
        selected_files: list[dict[str, Any]],
        pwd_id: str,
        stoken: str,
        share_dir_name: str,
        effective_share_parent: str,
        share_ctx_hint: str,
        cur_dest_fid: str | None,
        dest_dir_name: str,
        dest_relative_path: str,
        dest_file_names: set[str],
        ignore_extension: bool,
        tree: Tree,
        ensure_dir_node: Any,
    ) -> str | None:
        handoff_rename = self._handoff_rename()

        def finish_file(entry: dict[str, Any], saved_fid: str) -> None:
            raw = entry["raw"]
            name = entry["name"]
            fid = entry["fid"]
            target_name = entry["target_name"]
            q_decision = entry["q_decision"]
            destination = entry.get("destination")
            is_upgrade_replace = bool(
                not self.task_data.get("_cross_drive_trial") and not self.coexist and q_decision is not None
                and q_decision.action == "upgrade_replace"
                and q_decision.replace_target is not None
            )
            self._mark_changed_dir(dest_relative_path)
            if q_decision is not None and q_decision.ep_key:
                self._record_quality_saved_episode(
                    q_decision.ep_key,
                    was_fallback=(q_decision.action == "save_wait_fallback"),
                )
            final_name = name
            deferred_collision = bool(
                is_upgrade_replace
                and target_name != name
                and self._would_collide_with_replace_target(
                    target_name=target_name,
                    dest_relative_path=dest_relative_path,
                    replace_target=q_decision.replace_target,
                )
            )
            if not handoff_rename and not deferred_collision and target_name != name and saved_fid:
                if self._rename_one(fid=saved_fid, origin=name, target=target_name):
                    if self._last_renamed_fid:
                        saved_fid = self._last_renamed_fid
                    final_name = target_name
                    self._line(f"重命名: {name} → {target_name}")
            if self.task_data.get("_cross_drive_trial"):
                from app.services.drama_cross_drive import valid_saved_fid

                if not valid_saved_fid(saved_fid, fid):
                    raise RuntimeError("重命名后未得到有效文件标识")
            self._record_final_history_entry(
                origin_name=name, final_name=final_name, fid=saved_fid,
                relative_dir=dest_relative_path, file_size=self._coerce_quality_file_size(raw.get("size")))
            dest_file_names.add(_normalize_name(final_name, ignore_extension))
            self._line(f"转存: {share_dir_name}/{name}" + (f" → {final_name}" if final_name != name else ""))
            target_parent = ensure_dir_node()
            node_data = {
                "fid": saved_fid,
                "pdir_fid": str(cur_dest_fid or ""),
                "file_name": name,
                "file_name_re": final_name,
                "is_dir": False,
                "relative_dir": dest_relative_path,
            }
            node = tree.create_node(
                f"{name} -> {final_name}",
                f"file-{dest_dir_name or 'root'}-{fid}",
                parent=target_parent,
                data=node_data,
            )
            if is_upgrade_replace and not handoff_rename and (deferred_collision or final_name == target_name):
                dest_file_names.add(_normalize_name(target_name, ignore_extension))
                self._defer_upgrade(node, destination, target_name, q_decision.ep_key,
                                    q_decision.quality.label if q_decision.quality else None,
                                    q_decision.replace_target, self._coerce_quality_file_size(raw.get("size")))
            elif destination:
                destination.record_saved(final_name, saved_fid)

        chunks = self._ready_subdir_chunks(
            selected_files, dest_file_names, ignore_extension, share_dir_name, effective_share_parent, share_ctx_hint,
        )
        for chunk in chunks:
            requested = len(chunk)
            chunk, sub_locked = self._filter_subdir_chunk_by_gap_fill_slots(chunk, effective_share_parent or dest_relative_path)
            if len(chunk) != requested:
                self._wash_plan.complete = False
            if not chunk:
                continue
            context = f"{share_dir_name}/{chunk[0]['name']}"
            if len(chunk) > 1:
                context += f" 等 {len(chunk)} 项"
            if self.partial_reason != "quota_exhausted":
                if not cur_dest_fid:
                    cur_dest_fid = self._create_dest_subdir_fid(dest_relative_path)
                    if not cur_dest_fid:
                        self._finish_gap_fill_locks(sub_locked, saved_fids=None, names=None, outcome_override="skipped", error="目标子目录创建失败")
                        self._subdir_sync_failures += len(chunk)
                        self._line(f"FAIL: 目标子目录创建失败，跳过转存 {context}")
                        continue
                ok = self._save_items_tolerant(
                    pwd_id=pwd_id, stoken=stoken, to_pdir_fid=cur_dest_fid,
                    items=[e["raw"] for e in chunk], context=context, relative=dest_relative_path,
                    target_names={e["fid"]: e["target_name"] for e in chunk},
                )
                if not ok and self.partial_reason != "quota_exhausted":
                    self._finish_gap_fill_locks(sub_locked, saved_fids=None, names=None, outcome_override="unknown", error="子目录转存失败")
                    continue
            if self.partial_reason == "quota_exhausted":
                self._finish_gap_fill_locks(sub_locked, saved_fids=None, names=None, outcome_override="skipped", error="空间配额不足")
                for e in chunk:
                    label = str(e["target_name"] or e["name"] or "").strip()
                    if label and label not in self.missing_episodes:
                        self.missing_episodes.append(label)
                continue
            saved = self._last_saved_fids
            self._wash_plan.observe(saved, len(chunk), self._verified_receipts)
            self._finish_gap_fill_locks(sub_locked, saved_fids=saved, names=[str(e.get("target_name") or e.get("name") or "") for e in chunk])
            if not saved:
                continue
            if len(chunk) > 1 and len(saved) != len(chunk):
                self._subdir_sync_failures += len(chunk)
                self._line(f"FAIL: 无法逐项确认转存结果，跳过重命名 {context}")
                continue
            for index, entry in enumerate(chunk):
                saved_fid = str(saved[index] or "").strip()
                if not saved_fid:
                    self._subdir_sync_failures += 1
                    self._line(f"FAIL: 未确认转存结果 {share_dir_name}/{entry['name']}")
                    continue
                finish_file(entry, saved_fid)
            self._wash_plan.persist_history(self)
        return cur_dest_fid
