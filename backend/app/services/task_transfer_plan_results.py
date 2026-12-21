"""Quality selection, capacity checks and response formatting for read-only transfers."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import math
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.services import operation_logs
from app.services.library_episode_dedup import (
    collect_planned_video_archive_guard,
    is_archive_covered_by_planned_videos,
    is_archive_file,
)

logger = logging.getLogger(__name__)


def _format_bytes_human(num_bytes: int | float) -> str:
    val = float(max(0, num_bytes))
    units = ("B", "KB", "MB", "GB", "TB")
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(val)} B"
    return f"{val:.2f} {units[idx]}"


def _dedup_same_share_companion_archives(
    to_transfer: list[dict[str, Any]],
    skipped_items: list[dict[str, Any]],
    *,
    task_tmdb_title: str,
    media_type: str,
) -> tuple[list[dict[str, Any]], int, int]:
    """剔除同分享已有待转存视频覆盖的重复压缩包同伴，返回 (过滤后列表, 减少字节数, 跳过条数)。"""
    video_pairs = [
        (str(it.get("name") or ""), str(it.get("rel_path") or ""))
        for it in to_transfer
        if it.get("is_video")
    ]
    if not video_pairs or not any(not it.get("is_video") and is_archive_file(str(it.get("name") or "")) for it in to_transfer):
        return to_transfer, 0, 0
    planned_keys, planned_stems = collect_planned_video_archive_guard(
        video_pairs, task_tmdb_title=task_tmdb_title, media_type=media_type,
    )
    kept: list[dict[str, Any]] = []
    removed_bytes = 0
    removed_count = 0
    for it in to_transfer:
        name = str(it.get("name") or "")
        if not it.get("is_video") and is_archive_covered_by_planned_videos(
            name,
            planned_keys=planned_keys,
            planned_stems=planned_stems,
            full_path=str(it.get("rel_path") or ""),
            task_tmdb_title=task_tmdb_title,
            media_type=media_type,
        ):
            sz = int(it.get("size") or 0)
            removed_bytes += sz
            removed_count += 1
            skipped_items.append(
                {
                    "name": name,
                    "size": sz,
                    "reason": "同分享已包含对应视频文件，跳过重复压缩包",
                    "category": "library_dedup",
                    "action": "skip_existing",
                }
            )
            continue
        kept.append(it)
    return kept, removed_bytes, removed_count


def _resolve_account_remaining_space(
    db: Session | None,
    adapter: Any,
    account_name: str,
    *,
    fallback_remaining_bytes: int | None = None,
) -> int | None:
    """v2.20 Q3: 解析账号剩余空间（优先适配器实时容量，缺省回落至 DriveAccount.profile_json）。"""
    total_space: int | None = None
    used_space: int | None = None

    if hasattr(adapter, "get_account_config") and callable(adapter.get_account_config):
        try:
            cfg = adapter.get_account_config() or {}
            if isinstance(cfg, dict):
                t = cfg.get("total_space")
                u = cfg.get("used_space")
                if t is not None and u is not None:
                    total_space = int(t)
                    used_space = int(u)
        except Exception as exc:
            logger.debug("plan-transfer 查询适配器实时容量失败 account=%s err=%s", account_name, exc)

    if total_space is None or used_space is None:
        if db is None:
            return fallback_remaining_bytes
        try:
            acc = (
                db.execute(select(DriveAccount).where(DriveAccount.name == str(account_name or "").strip()))
                .scalars()
                .first()
            )
            if acc is not None and getattr(acc, "profile_json", None):
                prof = json.loads(acc.profile_json)
                if isinstance(prof, dict):
                    t = prof.get("total_space")
                    u = prof.get("used_space")
                    if t is not None and u is not None:
                        total_space = int(t)
                        used_space = int(u)
        except Exception as exc:
            logger.debug("plan-transfer 读取账号缓存容量失败 account=%s err=%s", account_name, exc)

    if total_space is not None and used_space is not None and total_space > 0:
        return max(0, int(total_space) - int(used_space))
    return fallback_remaining_bytes


def _build_zero_link_preview_payload(
    *,
    task_id: int,
    keyword: str,
    savepath: str,
    account_name: str,
    dedup_enabled: bool,
    eff_qp: Any,
    suggestions: list[dict[str, Any]],
    search_msg: str | None,
) -> dict[str, Any]:
    items_preview: list[dict[str, Any]] = []
    top_is_magnet = False
    for idx, item in enumerate(suggestions[:20]):
        url = str(item.get("shareurl") or "").strip()
        dt = str(item.get("drive_type") or "").strip().lower()
        is_mag = dt == "magnet" or url.lower().startswith("magnet:?")
        if idx == 0 and is_mag:
            top_is_magnet = True
        title = str(item.get("taskname") or item.get("content") or url).strip()
        items_preview.append(
            {
                "fid": f"candidate:{idx}",
                "origin_name": title,
                "target_name": title,
                "rel_path": title,
                "size": int(item.get("size") or 0),
                "action": "offline_fallback_preview" if is_mag else "candidate_preview",
                "drive_type": dt or ("magnet" if is_mag else "unknown"),
                "account_name": item.get("account_name"),
                "shareurl": url,
                "source": item.get("source"),
            }
        )

    if not items_preview:
        msg = f"零链接只读预演完成：暂未命中候选分享或磁力源（{search_msg or '可稍后自动追更重试'}），未修改任务配置"
    elif top_is_magnet:
        msg = f"零链接只读预演命中 {len(items_preview)} 条候选（首位为磁力离线源，正式运行时将走 115 磁力离线兜底，本次预演未创建离线任务）"
    else:
        from app.services.organize_records_query import DRIVE_TYPE_LABELS

        top_dt_raw = str(items_preview[0].get("drive_type") or "").strip().lower()
        top_dt = DRIVE_TYPE_LABELS.get(top_dt_raw, top_dt_raw or "网盘")
        msg = f"零链接只读预演命中 {len(items_preview)} 条候选（优先 {top_dt} 分享源），正式运行时将自动校验并转存，本次预演 0 写库"

    return {
        "ok": True,
        "dry_run": True,
        "zero_link_preview": True,
        "task_id": task_id,
        "taskname": keyword,
        "shareurl": "",
        "savepath": savepath,
        "account_name": account_name,
        "dedup_enabled": dedup_enabled,
        "only_after_episode": None,
        "only_after_season": None,
        "library_matched_files": 0,
        "candidate_count": len(suggestions),
        "verified_file_count": 0,
        "total_share_files": 0,
        "total_share_bytes": 0,
        "transfer_count": 0,
        "transfer_bytes": 0,
        "remaining_bytes": None,
        "required_bytes": 0,
        "risk_file_count": 0,
        "skipped_count": 0,
        "skipped_library_count": 0,
        "skipped_dest_count": 0,
        "skipped_filter_count": 0,
        "skipped_junk_count": 0,
        "skipped_quality_count": 0,
        "waiting_count": 0,
        "upgrade_count": 0,
        "wait_deadline": None,
        "quality_policy": {
            "enabled": eff_qp.enabled,
            "profile": eff_qp.profile,
            "source": eff_qp.source,
            "mode": eff_qp.mode,
            "target_quality": eff_qp.target_quality,
        },
        "items_to_transfer": [],
        "candidate_items": items_preview,
        "waiting_items": [],
        "skipped_items": [],
        "message": msg,
        "reason": "zero_link_readonly_preview",
    }


def _preview_zero_link_drama_transfer(
    db: Session,
    task: Task,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """v3.3.1 WP-D (INV-53): 零链接追剧任务纯只读转存预演（0 写 DB、0 改 shareurl、0 建离线任务）。"""
    from app.services import drama_source_reputation, resource_search
    from app.services.drama_quality_policy import resolve_effective_quality_policy
    from app.services.system_settings import get_drama_quality_policy

    extra: dict[str, Any] = {}
    if getattr(task, "extra_json", None):
        try:
            parsed = json.loads(task.extra_json)
            if isinstance(parsed, dict):
                extra = parsed
        except (TypeError, ValueError):
            extra = {}

    keyword = str(getattr(task, "taskname", "") or "").strip()
    if not keyword:
        raise bad_request("TASK_SHAREURL_EMPTY", "该任务当前没有分享链接与关键词，无法执行转存预演")

    pref_accs, _acc_map, ordered_drives, _bonus = drama_source_reputation.compute_effective_drive_priority_map(
        db, task, extra
    )
    magnet_enabled = bool(extra.get("magnet_fallback_enabled"))
    drive_types = list(ordered_drives)
    if magnet_enabled and "magnet" not in drive_types:
        drive_types.append("magnet")

    suggestions, _tok_updated, search_msg = resource_search.fetch_task_suggestions(
        db,
        keyword=keyword,
        deep=0,
        drive_types=drive_types or None,
        tmdb_id=getattr(task, "tmdb_id", None),
        media_type=getattr(task, "tmdb_media_type", None), persist_tokens=False,
    )

    eff_qp = resolve_effective_quality_policy(get_drama_quality_policy(db), task_or_data=task)
    return _build_zero_link_preview_payload(
        task_id=int(getattr(task, "id", 0) or 0),
        keyword=keyword,
        savepath=str(getattr(task, "savepath", "") or ""),
        account_name=(pref_accs[0] if pref_accs else str(getattr(task, "account_name", "") or "")),
        dedup_enabled=bool(extra.get("dedup_library_episodes", True)),
        eff_qp=eff_qp,
        suggestions=suggestions,
        search_msg=search_msg,
    )


def _compute_preview_same_stem_preserve(savepath: str, target_name: str, rt: Any) -> bool:
    if rt is None or not getattr(rt, "full_path", None) or not target_name:
        return False
    from app.services.drama_episode_slot import classify_upgrade_strm_relation

    base = "/" + str(savepath or "").strip().replace("\\", "/").strip("/")
    planned = f"{base.rstrip('/')}/{target_name}" if base != "/" else f"/{target_name}"
    return classify_upgrade_strm_relation(str(rt.full_path), planned) in ("exact_same_path", "same_strm_stem")


class TransferPlanResultsMixin:
    @staticmethod
    def _target_path_fields(file: dict, target_name: str) -> dict:
        if "target_subdir" not in file:
            return {}
        return {"target_subdir": file["target_subdir"], "target_name": target_name}

    def _choose_candidates(self, task):
        from app.services.drama_quality_policy import quality_candidate_sort_key

        if self.quality_video_candidates:
            grouped_by_ep: dict[str, list[dict[str, Any]]] = {}
            ep_order: list[str] = []
            for index, entry in enumerate(self.quality_video_candidates):
                ek = str(entry["decision"].ep_key)
                if self.coexist:
                    ek = str(index)
                elif self.destinations.auto:
                    ek = f"{entry['file']['target_subdir']}/{ek}"
                if ek not in grouped_by_ep:
                    grouped_by_ep[ek] = []
                    ep_order.append(ek)
                grouped_by_ep[ek].append(entry)

            for ek in ep_order:
                group = grouped_by_ep[ek]
                winner = max(
                    group,
                    key=lambda item: quality_candidate_sort_key(
                        item["decision"].quality,
                        hdr_preference=self.effective_quality_policy.hdr_preference,
                    ),
                )
                winner_dec = winner["decision"]
                for cand in group:
                    if cand is winner:
                        continue
                    cf = cand["file"]
                    cdec = cand["decision"]
                    self.skipped_quality += 1
                    self.skipped_items.append(
                        {
                            "name": cf["name"],
                            "size": int(cf["size"] or 0),
                            "reason": f"同集已择优保留更高画质版本（{winner_dec.quality.label}）",
                            "category": "quality_dedup",
                            "action": "skip_lower_quality_dup",
                            "ep_key": cdec.ep_key,
                            "quality": cdec.quality.label,
                            "quality_label": cdec.quality.label,
                        }
                    )

                wf = winner["file"]
                w_size = int(wf["size"] or 0)
                w_target = winner["target_name"]
                if winner_dec.action == "wait_higher_quality":
                    wait_entry = {
                        "fid": wf["fid"],
                        "name": wf["name"],
                        "target_name": w_target,
                        "rel_path": wf["rel_path"],
                        "size": w_size,
                        "action": "wait_higher_quality",
                        "category": "quality_wait",
                        "ep_key": winner_dec.ep_key,
                        "quality": winner_dec.quality.label,
                        "quality_label": winner_dec.quality.label,
                        "wait_deadline": winner_dec.wait_deadline,
                        "reason": winner_dec.reason,
                    }
                    wait_entry.update(self._target_path_fields(wf, w_target))
                    self.waiting_items.append(wait_entry)
                    self.skipped_items.append(wait_entry)
                else:
                    self.transfer_bytes += w_size
                    item_payload: dict[str, Any] = {
                        "fid": wf["fid"],
                        "name": wf["name"],
                        "target_name": w_target,
                        "rel_path": wf["rel_path"],
                        "size": w_size,
                        "is_video": True,
                        "action": winner_dec.action,
                        "ep_key": winner_dec.ep_key,
                        "quality": winner_dec.quality.label,
                        "quality_label": winner_dec.quality.label,
                    }
                    item_payload.update(self._target_path_fields(wf, w_target))
                    if winner_dec.action == "upgrade_replace":
                        self.upgrade_count += 1
                        rt = winner_dec.replace_target
                        item_payload["replace_old_name"] = rt.file_name if rt is not None else None
                        item_payload["replace_old_quality"] = rt.quality_label if rt is not None else None
                        item_payload["same_stem_preserve_progress"] = _compute_preview_same_stem_preserve(
                            str(getattr(task, "savepath", "") or ""), "/".join(filter(None, [wf.get("target_subdir"), w_target])), rt
                        )
                    self.to_transfer.append(item_payload)

        self.to_transfer, dup_arc_bytes, dup_arc_count = _dedup_same_share_companion_archives(
            self.to_transfer,
            self.skipped_items,
            task_tmdb_title=self.tmdb_series_title or self.taskname_str,
            media_type=self.eff_media_type,
        )
        if dup_arc_count:
            self.transfer_bytes = max(0, self.transfer_bytes - dup_arc_bytes)
            self.skipped_library += dup_arc_count

        if self.to_transfer or self.skipped_items:
            from natsort import natsorted

            if self.to_transfer:
                self.to_transfer = natsorted(self.to_transfer, key=lambda it: str(it.get("rel_path") or it.get("name") or ""))
            if self.skipped_items:
                self.skipped_items = natsorted(self.skipped_items, key=lambda it: str(it.get("name") or ""))

        transfer_ep_keys = {str(it.get("ep_key")) for it in self.to_transfer if it.get("ep_key")}
        if transfer_ep_keys and self.waiting_items:
            self.waiting_items = [w for w in self.waiting_items if str(w.get("ep_key")) not in transfer_ep_keys]
            self.skipped_items = [
                s for s in self.skipped_items
                if not (s.get("action") == "wait_higher_quality" and str(s.get("ep_key")) in transfer_ep_keys)
            ]

    def _summary(self, task, db, _session_factory, *, readonly=False):
        earliest_wait_deadline = min(
            (str(w["wait_deadline"]) for w in self.waiting_items if w.get("wait_deadline")),
            default=None,
        )

        risk_file_count = int(self.risk_counter[0])
        # v2.20 Q3: 预演阶段剩余空间前置校验（计划总量 * 1.05 > 账号剩余空间 → ok=false, reason="insufficient_space"）
        remaining_bytes = _resolve_account_remaining_space(db, self.adapter, self.resolved_account_name, fallback_remaining_bytes=self.fallback_remaining_bytes) if self.transfer_bytes > 0 else None
        required_bytes = int(math.ceil(self.transfer_bytes * 1.05)) if self.transfer_bytes > 0 else 0
        insufficient_space = bool(
            self.transfer_bytes > 0
            and remaining_bytes is not None
            and (self.transfer_bytes * 1.05) > remaining_bytes
        )

        reason: str | None = None
        if insufficient_space:
            reason = "insufficient_space"
            message = (
                f"空间不足：剩余 {_format_bytes_human(remaining_bytes or 0)}、"
                f"本次需要 {_format_bytes_human(required_bytes)}（含 5% 余量）"
            )
        else:
            wait_note = f" / 等待高画质 {len(self.waiting_items)}" if self.waiting_items else ""
            qual_note = f" / 画质过滤 {self.skipped_quality}" if self.skipped_quality else ""
            upgrade_note = f"（含洗版升级 {self.upgrade_count}）" if self.upgrade_count else ""
            message = (
                f"预演完成：源分享 {len(self.share_files)} 个文件 → 将转存 {len(self.to_transfer)} 个{upgrade_note}"
                f"（约 {_format_bytes_human(self.transfer_bytes)}），跳过 {len(self.skipped_items)} 个"
                f"（库内已入库 {self.skipped_library} / 过滤非媒体归档 {self.skipped_junk} / 目标已存在 {self.skipped_dest} / 规则过滤 {self.skipped_filter}{wait_note}{qual_note}）"
            )

        # v2.20 Q5: 风控文件计数 > 0 时追加 reason 并记录 monitor_organize partial 操作日志
        if risk_file_count > 0:
            risk_note = f"风控文件 {risk_file_count} 个已跳过"
            reason = f"{reason}；{risk_note}" if reason else risk_note
            message = f"{message}；{risk_note}"
        if risk_file_count > 0 and not readonly:
            try:
                from contextlib import nullcontext
                from app.db.session import SessionLocal as _DefaultSL

                _open_w = (lambda: nullcontext(db)) if db is not None else (_session_factory or _DefaultSL)
                with _open_w() as _wdb:
                    operation_logs.write_operation_log(
                        _wdb,
                        module="monitor_organize",
                        action="risk_file_skip",
                        status="partial",
                        trigger="manual",
                        target_type="task",
                        target_id=str(int(task.id)),
                        target_name=str(task.taskname or ""),
                        summary=risk_note,
                        detail={
                            "task_id": int(task.id),
                            "account_name": self.resolved_account_name,
                            "risk_file_count": risk_file_count,
                        },
                    )
                    _wdb.commit()
            except Exception as log_exc:
                logger.debug("plan-transfer 写入风控文件跳过日志失败 task_id=%s err=%s", task.id, log_exc)

        result: dict[str, Any] = {
            "ok": not insufficient_space and not self.order_failure,
            "dry_run": True,
            "task_id": int(task.id),
            "taskname": str(task.taskname or ""),
            "shareurl": self.shareurl,
            "savepath": str(task.savepath or ""),
            "account_name": self.resolved_account_name,
            "dedup_enabled": self.dedup_enabled,
            "only_after_episode": self.only_after_int, "only_after_season": self.only_after_season_int,
            "library_matched_files": len(self.existing_keys),
            "total_share_files": len(self.share_files),
            "total_share_bytes": self.total_share_bytes,
            "transfer_count": len(self.to_transfer),
            "transfer_bytes": self.transfer_bytes,
            "remaining_bytes": remaining_bytes,
            "required_bytes": required_bytes,
            "risk_file_count": risk_file_count,
            "skipped_count": len(self.skipped_items),
            "skipped_library_count": self.skipped_library,
            "skipped_dest_count": self.skipped_dest,
            "skipped_filter_count": self.skipped_filter,
            "skipped_junk_count": self.skipped_junk,
            "skipped_quality_count": self.skipped_quality,
            "waiting_count": len(self.waiting_items),
            "upgrade_count": self.upgrade_count,
            "wait_deadline": earliest_wait_deadline,
            "quality_policy": {
                "enabled": self.effective_quality_policy.enabled,
                "profile": self.effective_quality_policy.profile,
                "source": self.effective_quality_policy.source,
                "mode": self.effective_quality_policy.mode,
                "target_quality": self.effective_quality_policy.target_quality,
            },
            "items_to_transfer": self.to_transfer[:200],
            "waiting_items": self.waiting_items[:200],
            "skipped_items": self.skipped_items[:200],
            "message": message,
        }
        if reason:
            result["reason"] = reason
        if self.order_failure:
            result.update(reason=self.order_failure, status="needs_confirm")
        return result
