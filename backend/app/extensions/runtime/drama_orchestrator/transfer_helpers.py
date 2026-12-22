"""追剧转存试存冲突检测、配额停止与子目录分片过滤辅助 Mixin。"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from app.extensions.adapters import quark_tasks
from app.extensions.runtime.drama_orchestrator.common import _normalize_name


class DramaTransferHelpersMixin:
    def _check_trial_conflict(self, response):
        if not self.task_data.get("_cross_drive_trial") or not isinstance(response, dict):
            return
        if quark_tasks.error_code(response) == "410004":
            operation = self.task_data.get("_trial_operation")
            if operation is not None:
                operation["conflict_code"] = "410004"
            raise RuntimeError("同名文件已存在，不能确认本次转存成功")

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
