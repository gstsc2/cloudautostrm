from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deadline import remaining_seconds, run_with_deadline
from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.guessit_fallback import guessit_title_episode_numbers
from app.schemas.task_browse import SharePreviewBatchIn, SharePreviewBatchItemOut
from app.services import drama_variety as variety, drama_autosource_ephemeral as ephemeral
from app.services.drama_run_policy import (
    drama_runner, pending_trial, _pick_drive_type, _list_enabled_drive_types, _pick_int, _pick_datetime_value,
)
from app.services import drama_link_stability as stability_log, drama_share_queue_policy as policy
from app.services import drama_search_batch as search_batch, drama_share_repair_gates as repair_gates
from app.services.drama_gap_delivery import delivery_eligibility
from app.services.share_preview_outcome import is_preview_usable_for_binding, preview_link_status
from app.services.drama_gap_fill_policy import merge_task_extra_fields, record_active_link_episode_hint
from app.services.drama_share_expiry import (
    classify_share_failure, redact_share_url_for_log, rewrite_share_subdir_url_preserving_code,
    share_stability, stability_key, suggestion_with_code,
)
from app.services.invalid_share_links import canonical_share_key, list_invalid_shareurls
from app.services.drama_cross_drive import backup_error, matching_account, needs_initial_account, stage_backup
from app.services.resource_grouping import expand_suggestions
from app.services.drama_content_guard import (
    estimate_expected_aired_episodes, preview_episode_files, preview_max_episode, work_year,
    resolve_dynamic_initial_min_files,
)
from app.services.library_episode_dedup import extract_episode_signature
from app.services.task_savepath_snapshot import is_main_episode_name
from app.services.outbound_probe_coordinator import outbound_probe_coordinator
from app.services.resource_search import ensure_default_sources, fetch_task_suggestions
from app.services.resource_share_identity import (
    adjust_multi_season_title_progress, build_season_aware_search_queries, confirmed_special_episodes,
    derive_target_season_for_task, extract_explicit_target_season, extract_max_tmdb_season,
    is_foreign_explicit_season_candidate, resolve_explicit_season_candidate_progress,
)
from app.services.savepath_reanchor import reanchor_task_savepath_for_drive
from app.services.share_preview_batch import main_episode_pairs, preview_share_batch
from app.services.task_share_links import replace_active_link
from app.services.title_match import extract_progress, share_identity_conflicts, title_matches_names
from app.services.drama_update_progress import (
    EpisodeSlotMapper, collect_saved_library_pairs, existing_episode_pairs, resolve_saved_task_progress,
)
from app.services.title_vector_match import is_vector_fallback_enabled, vector_recall
from app.services.tmdb_cache import get_tmdb_detail_cached

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _TMDBContext:
    names: list[str]
    detail: dict[str, Any] | None


@dataclass(slots=True)
class _ResolvedCandidate:
    shareurl: str
    taskname: str
    datetime_value: str
    preview: SharePreviewBatchItemOut
    season: int | None
    episode: int
    size: int
    season_source: str = "file_explicit"


@dataclass(slots=True)
class _PreparedSuggestion:
    suggestion: dict[str, Any]
    shareurl: str
    taskname: str
    datetime_value: str
    season: int | None
    episode: int | None


def _task_extra(task: Any) -> dict[str, Any]:
    return ephemeral.json_object(getattr(task, "extra_json", None))


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for raw in values if (value := str(raw or "").strip())))


def _is_auto_update_enabled(task: Any) -> bool:
    extra = _task_extra(task)
    return not drama_runner(extra).selected and bool(
        extra.get("auto_update_115_shareurl") or extra.get("dynamic_search_each_run")
        or get_auto_search_config(task).get("enabled")
    )


def get_auto_search_config(task: Any) -> dict[str, Any]:
    extra = _task_extra(task)
    raw = extra.get("auto_search")
    return raw if isinstance(raw, dict) else {}


def is_115_auto_update_task(db: Session, task: Any, *, respect_toggle: bool = True) -> bool:
    """兼容旧名称，同时支持 F-064/F-073 全网盘追剧自动搜源（extra.auto_search.enabled）。"""
    if str(getattr(task, "task_type", "") or "") != "drama":
        return False
    auto_search = get_auto_search_config(task)
    runner = drama_runner(_task_extra(task))
    if runner.selected or (respect_toggle and repair_gates.manual_search_locked(task)):
        return False
    is_generic_auto = runner.automatic or bool(auto_search.get("enabled"))
    drive_type = _pick_drive_type(db, task)
    if not is_generic_auto:
        if not drive_type or (respect_toggle and drive_type != "115"):
            return False
        if respect_toggle and not bool(_task_extra(task).get("auto_update_115_shareurl")):
            return False
        if str(getattr(task, "tmdb_media_type", "") or "").strip().lower() != "tv":
            return False
        try:
            return int(getattr(task, "tmdb_id", 0) or 0) > 0
        except Exception as exc:
            logger.debug("check task tmdb_id failed: %s", exc)
            return False
    # F-064 / F-073: 全网盘任务级自动搜源（未指定账号/驱动时自动回落到全部已启用账号驱动）
    if drive_type or (auto_search.get("preferred_drives") or []):
        return True
    return bool(_list_enabled_drive_types(db))


def _load_tmdb_context(db: Session, task: Any) -> _TMDBContext | None:
    try:
        tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    except Exception as exc:
        logger.debug("parse task tmdb_id failed: %s", exc)
        return None
    if tmdb_id <= 0:
        return None
    raw_mt = str(getattr(task, "tmdb_media_type", "") or "").strip().lower()
    eff_mt = "movie" if raw_mt == "movie" else "tv"
    configured, detail, *_ = get_tmdb_detail_cached(db, media_type=eff_mt, tmdb_id=tmdb_id)
    if not configured or not isinstance(detail, dict):
        return None
    keys = ("title", "original_title", "name", "original_name") if eff_mt == "movie" else ("name", "original_name")
    names = _dedupe_preserve_order([detail.get(key) for key in keys])
    if not names:
        return None
    return _TMDBContext(names=names, detail=detail)


def _extract_season_episode_from_title(title: str) -> tuple[int | None, int | None]:
    return extract_progress(str(title or ""))


def _resolve_title_progress(title: str, *, tv_seasons: list[dict[str, Any]] | None = None) -> tuple[int | None, int | None]:
    contract = repair_gates.parse_progress_marker_contract(title, tv_seasons=tv_seasons)
    if contract.interpretation_kind == "range_hint" and contract.episode is None:
        # 门② 最小契约：日期型期号范围线索（如 更新至1217期）绝不回落 guessit 产出 E1217
        return contract.season, None
    season, episode = _extract_season_episode_from_title(title)
    if season is not None and episode is not None:
        return season, episode
    guessed_season, guessed_episode = guessit_title_episode_numbers(
        title,
        tv_seasons=tv_seasons,
        trace_tag="shareurl_autoupdate",
    )
    if guessed_season is not None or guessed_episode is not None:
        return guessed_season, guessed_episode
    return season, episode


def _title_matches_tmdb_names(title: str, names: list[str]) -> bool:
    return title_matches_names(str(title or ""), names)


def _preview_by_shareurl(
    db: Session,
    shareurls: list[str],
    *,
    on_progress: Any = None,
    max_workers: int = 6,
    per_item_timeout_s: float = 5.0,
    total_budget_s: float | None = 45.0,
) -> tuple[dict[str, SharePreviewBatchItemOut], bool]:
    if not shareurls:
        return {}, False
    from app.db.session import worker_read_session

    with worker_read_session(db) as reader:
        out, changed = preview_share_batch(
            reader, SharePreviewBatchIn(shareurls=shareurls, account_name=None), on_progress=on_progress,
            max_workers=max_workers, per_item_timeout_s=per_item_timeout_s, total_budget_s=total_budget_s,
        )
    mapping = {url: row for row in out.items or [] if (url := str(getattr(row, "shareurl", "") or "").strip())}
    return mapping, bool(changed)


def _drill_collections(db, suggestions, previews, names, audit, deadline):
    """只下钻一层。拒绝有歧义的根目录，子目录仍须独立通过完整预览和门③。"""
    from app.services.share_identify import mixed_files, scoped_preview_matches, unique_collection_child

    changed = False
    for item in suggestions:
        url = item["shareurl"]
        root = previews.get(url)
        if (not getattr(root, "ok", False) or share_stability(root) < 0
                or max(len(getattr(root, key, None) or ()) for key in ("root_dir_names", "root_dirs", "subdirs")) < 2
                or not mixed_files(root, db)):
            continue
        previews.pop(url)
        try:
            code = item.get("share_pwd") or item.get("password") or item.get("passcode")
            child = unique_collection_child(db, root, names, deadline, code)
            if not child or not (budget := remaining_seconds(deadline)):
                continue
            name, fid = child
            scoped, pwd = rewrite_share_subdir_url_preserving_code(url, code, fid)
            if scoped in audit.rows:
                continue
            fresh, updated = _preview_by_shareurl(db, [scoped], per_item_timeout_s=min(5, budget), total_budget_s=budget)
            changed |= updated
            preview = fresh.get(scoped)
            if time.monotonic() >= deadline or not scoped_preview_matches(preview, scoped, fid, db):
                continue
            # 分享标题通常仍是合集名，改用本次实际选择的子目录名。
            title = preview.share_title if preview.share_title != root.share_title else None
            previews[scoped] = preview.model_copy(update={
                "share_title": title or name, "resolved_pdir_fid": fid,
                "root_dir_names": [name, *preview.root_dir_names] if title else preview.root_dir_names,
            })
            item.update(shareurl=scoped, share_pwd=pwd)
            audit.rows[scoped] = audit.rows.pop(url)
        except Exception as exc:
            logger.debug("合集子目录核验失败 (%s)", type(exc).__name__)
    return changed


from app.services.drama_quality_policy import detect_resolution_rank


def _resolve_current_progress(
    current_preview: SharePreviewBatchItemOut | None,
    *,
    global_words: Any = None, mapper: EpisodeSlotMapper | None = None,
) -> tuple[int | None, int | None]:
    """T4 (R2-111): 优先复用 library_episode_dedup.extract_episode_signature（支持沉浸/加更/抢鲜/上下/第N期）与全局偏移词。"""
    # 本地文件名偏移计算不含分享链接。网盘预览仍须完成扫描。
    local_names = global_words and not any(hasattr(current_preview, k) for k in ("shareurl", "ok", "preview_complete", "preview_state"))
    if current_preview is None or (not local_names and not is_preview_usable_for_binding(current_preview)):
        return None, None
    mapper = mapper or EpisodeSlotMapper(None)
    pairs = getattr(current_preview, "episode_pairs", None) or ()
    best_key = max(policy.preview_slots(pairs, mapper), default=None) if not global_words else None
    latest = getattr(current_preview, "latest_video", None)
    latest_name = getattr(latest, "name", None)
    samples = getattr(current_preview, "sample_names", None) or []
    names_to_scan = dict.fromkeys(filter(None, [latest_name, *samples]))

    from app.services.drama_episode_slot import apply_global_ep_offset_to_slot, is_sample_filename

    for nm in names_to_scan:
        if variety.preview_excluded(current_preview, nm) or is_sample_filename(nm):
            continue
        try:
            sig = extract_episode_signature(nm)
            sn, ep = mapper.from_name(nm, sig["season"] if sig.get("season") is not None else 1, sig.get("episode"), signature=sig)
            if ep is not None and int(ep) > 0:
                if global_words:
                    adj_sn, adj_ep = apply_global_ep_offset_to_slot(nm, "", sn, int(ep), global_words=global_words)
                    sn, ep = int(adj_sn if adj_sn is not None else sn), int(adj_ep or ep)
                key = (sn, int(ep))
                if best_key is None or key > best_key:
                    best_key = key
        except Exception as exc:
            logger.debug("extract_episode_signature failed name=%s err=%s", nm, exc)

    if best_key is not None:
        return best_key

    if latest_name and (variety.role(latest_name) == "derivative" or not is_main_episode_name(latest_name)):
        return None, None
    season = getattr(latest, "season", None)
    episode = _pick_int(getattr(latest, "episode", None))
    return mapper.from_name(latest_name or "", season, episode)


def extract_share_quality_metrics(
    preview: SharePreviewBatchItemOut | None,
    *,
    shareurl: str = "",
    fallback_title: str = "",
    season: int | None = None,
    episode: int | None = None,
    updated_ts: int = 0, mapper: EpisodeSlotMapper | None = None,
) -> dict[str, Any]:
    """T4 (R2-111): 提取单个分享源的多维质量指标，用于多维打分与降级守门。"""
    if not getattr(preview, "preview_complete", True):
        preview = season = episode = None
    latest = getattr(preview, "latest_video", None) if preview is not None else None
    latest_name = str(getattr(latest, "name", "") or "") if latest is not None else ""
    sample_names = list(getattr(preview, "sample_names", None) or []) if preview is not None else []
    files = int(getattr(preview, "video_count", None) or 0) if preview is not None else 0
    if getattr(preview, "video_count", None) is None and latest is not None:
        files = 1
    total_bytes = int(getattr(preview, "total_bytes", None) or 0) if preview is not None else 0
    max_file_size = int(getattr(preview, "max_file_size", None) or 0) if preview is not None else 0
    latest_size = int(_pick_int(getattr(latest, "size", None)) or 0) if latest is not None else 0
    if max_file_size <= 0:
        max_file_size = latest_size
    if total_bytes <= 0:
        total_bytes = max_file_size

    p_season, p_ep = _resolve_current_progress(preview, mapper=mapper)
    eff_season = int(season) if season is not None else p_season
    eff_ep = int(episode or p_ep or 0) if (episode or p_ep) else None
    max_ep_label = f"S{eff_season:02d}E{eff_ep:02d}" if (eff_season is not None and eff_ep is not None) else None

    res_rank, res_label = detect_resolution_rank(" ".join([latest_name, *sample_names[:5]]))
    if res_rank == 1:
        res_rank, res_label = detect_resolution_rank(fallback_title)
    slots = main_episode_pairs([latest_name, *sample_names])
    # Re-evaluate fully sampled cached previews that may still include trailers.
    confirmed = {tuple(pair) for pair in (getattr(preview, "episode_pairs", None) or ())}
    if confirmed:
        # A bare episode in a season directory must not create an extra S01 slot.
        if files <= len(sample_names) or (files == 1 and latest_name):
            episodes = {ep for _, ep in slots}
            confirmed = {pair for pair in confirmed if pair[1] in episodes}
        confirmed_eps = {ep for _, ep in confirmed}
        slots = confirmed | {pair for pair in slots if pair[1] not in confirmed_eps}
    if not slots and files == 1 and not latest_name and not sample_names and p_season is not None and p_ep:
        slots.add((p_season, p_ep))
    return {
        "episode_pairs": sorted(policy.preview_slots(slots, mapper) if mapper else slots),
        "shareurl": shareurl or (str(getattr(preview, "shareurl", "") or "") if preview is not None else ""),
        "files": files,
        "bytes": total_bytes,
        "max_file_size": max_file_size,
        "season": eff_season,
        "episode": eff_ep,
        "max_ep": max_ep_label,
        "resolution_rank": res_rank,
        "resolution": res_label,
        "updated_ts": int(updated_ts or 0),
    }


def evaluate_share_candidate_upgrade(
    current: dict[str, Any],
    candidate: dict[str, Any],
    *,
    allow_downgrade: bool = False,
    recover_equivalent: bool = False,
    missing_se: set[tuple[int, int]] | None = None,
    expected_episodes: int | None = None,
    media_type: str = "tv", healthy_main: bool = True,
) -> tuple[bool, str, dict[str, Any]]:
    """先校验覆盖、体积和画质，再判断能否升级或在故障恢复时等价接管。"""
    cur_files = int(current.get("files") or 0)
    new_files = int(candidate.get("files") or 0)
    cur_bytes = int(current.get("bytes") or 0)
    new_bytes = int(candidate.get("bytes") or 0)
    cur_single = int(current.get("max_file_size") or 0)
    new_single = int(candidate.get("max_file_size") or 0)
    cur_res = int(current["resolution_rank"]) if current.get("resolution_rank") is not None else 1
    new_res = int(candidate["resolution_rank"]) if candidate.get("resolution_rank") is not None else 1
    cur_se = (
        (int(current["season"]), int(current["episode"]))
        if current.get("season") is not None and current.get("episode") is not None
        else None
    )
    new_se = (
        (int(candidate["season"]), int(candidate["episode"]))
        if candidate.get("season") is not None and candidate.get("episode") is not None
        else None
    )

    diff = {
        "old": {
            "shareurl": current.get("shareurl") or "",
            "files": cur_files,
            "bytes": cur_bytes,
            "max_file_size": cur_single,
            "max_ep": current.get("max_ep"),
            "resolution": current.get("resolution") or "unknown",
        },
        "new": {
            "shareurl": candidate.get("shareurl") or "",
            "files": new_files,
            "bytes": new_bytes,
            "max_file_size": new_single,
            "max_ep": candidate.get("max_ep"),
            "resolution": candidate.get("resolution") or "unknown",
        },
        "reason": "",
    }

    # 1. 降级硬守卫（allow_downgrade=False 默认开启）
    if new_files <= 0:
        diff["reason"] = "候选分享无视频"
        return False, "skip_downgrade", diff
    evidence = candidate.get("episode_pairs", [new_se] if new_files == 1 and new_se else []) or ()
    fills_gap = bool(missing_se and any(tuple(slot) in missing_se for slot in evidence))
    protected = policy.protect_bundle(
        cur_files, new_files, healthy=healthy_main and not recover_equivalent, media_type=media_type,
    )
    if fills_gap and cur_files > 1 and new_files == 1 and not protected:
        diff["reason"] = "单集补缺链接不能替换多文件主链"
        return False, "skip_downgrade", diff
    is_initial_zero_link = cur_files <= 0 and cur_bytes <= 0 and cur_se is None
    is_next_season_advance = (
        not is_initial_zero_link and cur_se is not None and new_se is not None
        and new_se[0] == cur_se[0] + 1 and new_files > 0
    )
    # 单集新增和补缺沿用相同的体积和清晰度护栏。
    is_single_ep_increment = bool(
        not is_initial_zero_link
        and new_files == 1
        and new_se is not None
        and cur_se is not None
        and (new_se > cur_se or fills_gap)
        and (new_bytes == 0 or new_bytes >= 150 * 1024 * 1024)
        and (cur_single <= 0 or new_single <= 0 or new_single >= cur_single * 0.8 or new_res > cur_res)
        and not (cur_res >= 3 and new_res >= 0 and new_res != 1 and new_res < cur_res)
    )
    if recover_equivalent and (new_res < cur_res or (new_se is None and media_type != "movie")):
        diff["reason"] = "故障恢复不能降低画质或绑定空目录"
        return False, "skip_downgrade", diff
    if policy.unsafe_unknown_4k(cur_res, new_res, new_bytes, cur_single, new_single):
        diff["reason"] = "候选清晰度未知且体积不足，无法确认 4K 画质"
        return False, "skip_downgrade", diff
    if not allow_downgrade:
        if is_initial_zero_link:
            from app.core.settings import settings as _app_settings

            min_files = max(1, int(getattr(_app_settings, "drama_initial_search_min_files", 10) or 10))
            min_bytes = max(0, int(getattr(_app_settings, "drama_initial_search_min_bytes", 5 * 1024 * 1024 * 1024) or 0))
            effective_min_files = (
                resolve_dynamic_initial_min_files(
                    min_files,
                    expected_episodes=expected_episodes,
                    media_type=media_type,
                )
                if (expected_episodes is not None or str(media_type or "").strip().lower() == "movie")
                else min_files
            )
            if new_bytes > 0 and new_bytes < 200 * 1024 * 1024:
                diff["reason"] = f"needs_manual: 首次搜源体积过小（{new_bytes} < 200 MiB）"
                return False, "needs_manual", diff
            if new_se is not None and new_se[1] >= 4 and new_files == 1:
                diff["reason"] = f"needs_manual: 宣称已至 {candidate.get('max_ep')} 但仅含 1 个视频文件"
                return False, "needs_manual", diff
            if effective_min_files < min_files and new_files > 0 and new_bytes > 0:
                avg_bytes = new_bytes / new_files
                if avg_bytes < 80 * 1024 * 1024:
                    diff["reason"] = (
                        f"needs_manual: 新剧动态门槛命中但均集体积过小"
                        f"（avg={int(avg_bytes)} < 80 MiB，疑似预告片/广告）"
                    )
                    return False, "needs_manual", diff
            if (new_files > 0 or new_bytes > 0) and (new_files < effective_min_files and new_bytes < min_bytes):
                diff["reason"] = (
                    f"needs_manual: 零链接首次搜源未达绝对质量下限"
                    f"（files={new_files} < {effective_min_files} 且 bytes={new_bytes} < {min_bytes}，请人工确认）"
                )
                return False, "needs_manual", diff
        # 新一季可能刚开播，不与上一季比较集数和体积，但仍要排除预告片和广告。
        if is_next_season_advance:
            if new_bytes > 0 and new_bytes / new_files < 80 * 1024 * 1024:
                diff["reason"] = "新一季的单集平均体积过小，可能是预告片或广告"
                return False, "skip_downgrade", diff
        elif not is_single_ep_increment:
            if cur_files > 0 and new_files > 0 and new_files < cur_files * 0.5:
                diff["reason"] = f"候选文件数偏少（仅 {new_files} 个，当前 {cur_files} 个）"
                return False, "skip_downgrade", diff
            if cur_bytes > 0 and new_bytes > 0 and new_bytes < cur_bytes * 0.5:
                diff["reason"] = f"候选体积偏小（约 {new_bytes / 1073741824:.1f} GB，当前约 {cur_bytes / 1073741824:.1f} GB）"
                return False, "skip_downgrade", diff
            if cur_files > 0 and new_files > 0 and new_files < cur_files:
                diff["reason"] = f"候选集数少于当前主链（{new_files} 集 < {cur_files} 集）"
                return False, "skip_downgrade", diff
            if cur_single > 0 and new_single > 0 and new_single < cur_single * 0.8 and new_res <= cur_res:
                diff["reason"] = f"候选单集体积偏小（约 {new_single / 1073741824:.2f} GB/集，当前约 {cur_single / 1073741824:.2f} GB/集）"
                return False, "skip_downgrade", diff
        if cur_res >= 3 and new_res >= 0 and new_res != 1 and new_res < cur_res:
            diff["reason"] = f"候选清晰度低于当前主链（{candidate.get('resolution')} < {current.get('resolution')}）"
            return False, "skip_downgrade", diff

    if cur_se and new_se and new_se[0] > cur_se[0] + 1:
        diff["reason"] = f"skip_cross_season_jump: 禁止跨多季跳变（{current.get('max_ep')} -> {candidate.get('max_ep')}）"
        return False, "skip_cross_season_jump", diff
    if protected:
        diff["reason"] = "单集补存，保留合集主链"
        return False, "queue_episode" if is_single_ep_increment or is_next_season_advance else "skip_downgrade", diff
    if media_type == "movie" and (recover_equivalent or is_initial_zero_link):
        diff["reason"] = "recover_equivalent" if recover_equivalent else "upgrade_initial"
        return True, diff["reason"], diff
    if cur_se is not None and new_se is not None:
        if fills_gap:
            diff["reason"] = "upgrade_coverage: 补齐缺集"
            return True, "upgrade_coverage", diff
        if new_se > cur_se:
            tag = "upgrade_single_episode" if is_single_ep_increment else "upgrade_episode"
            diff["reason"] = f"{tag}: {current.get('max_ep')} -> {candidate.get('max_ep')}"
            return True, tag, diff
        if recover_equivalent and new_se == cur_se:
            diff["reason"] = "recover_equivalent"
            return True, "recover_equivalent", diff
        if new_se < cur_se:
            diff["reason"] = f"not_higher_episode: {candidate.get('max_ep')} < {current.get('max_ep')}"
            return False, "no_better_candidate", diff

    if missing_se is None and cur_files > 0 and new_files > cur_files:
        diff["reason"] = f"upgrade_coverage: 文件数 {cur_files} -> {new_files}"
        return True, "upgrade_coverage", diff

    if new_res > cur_res and (cur_bytes <= 0 or new_bytes >= cur_bytes * 0.8):
        diff["reason"] = f"upgrade_resolution: {current.get('resolution')} -> {candidate.get('resolution')}"
        return True, "upgrade_resolution", diff

    if cur_se is None and new_se is not None:
        diff["reason"] = f"upgrade_initial: {candidate.get('max_ep')}"
        return True, "upgrade_initial", diff

    diff["reason"] = "no_better_candidate"
    return False, "no_better_candidate", diff


def build_pending_episode_share_queue(
    candidates: list[dict[str, Any]],
    *,
    library_existing_episodes: Any = None,
    baseline_se: tuple[int, int] | None = None,
    missing_se: set[tuple[int, int]] | None = None,
    max_items: int = 12,
    now_utc: datetime | None = None,
    latest_primary: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], bool]:
    """v2.61.3 (WP-2.2 / INV-17): 多集单文件候选取并集并升序排队列；同轮存在覆盖最新集的全包候选时全包严格优先。

    返回 `(primary_item, pending_queue_items, full_pack_won)`。
    """
    existing_se = existing_episode_pairs(library_existing_episodes)
    full_packs: list[dict[str, Any]] = []
    single_eps: list[dict[str, Any]] = []
    for cand in (candidates or []):
        if not isinstance(cand, dict):
            continue
        url = str(cand.get("url") or cand.get("shareurl") or "").strip()
        if not url:
            continue
        raw_sn = str(cand["season"] if cand.get("season") is not None else "").strip()
        raw_ep = str(cand.get("episode") or "").strip()
        if not (raw_sn.isdigit() and raw_ep.isdigit()):
            continue
        sn, ep = int(raw_sn), int(raw_ep)
        if sn <= 0 or ep <= 0:
            continue
        files_cnt = int(cand.get("files") or 0)
        norm = {
            **cand,
            "url": url,
            "season": sn,
            "episode": ep,
            "files": files_cnt,
            "resolution_rank": int(cand.get("resolution_rank") or 1),
            "bytes": int(cand.get("bytes") or 0),
            "health_score": int(cand.get("health_score") or 0),
        }
        if files_cnt >= 3:
            full_packs.append(norm)
        elif files_cnt == 1:
            single_eps.append(norm)

    max_single_se = max(((c["season"], c["episode"]) for c in single_eps), default=None)
    if full_packs:
        best_pack = max(
            full_packs,
            key=lambda c: (
                c["season"],
                c["episode"],
                c["resolution_rank"],
                c["files"],
                c["bytes"],
                c["health_score"],
            ),
        )
        if max_single_se is None or (best_pack["season"], best_pack["episode"]) >= max_single_se:
            return best_pack, [], True

    grouped: dict[tuple[int, int], dict[str, Any]] = {}
    for c in single_eps:
        se = (c["season"], c["episode"])
        if se in existing_se:
            continue
        if baseline_se is not None and se <= baseline_se and se not in (missing_se or ()):
            continue
        prev = grouped.get(se)
        rank_fields = ("_stability", "_tier", "resolution_rank", "bytes", "health_score")
        if prev is None or tuple(c.get(k, 1) for k in rank_fields) > tuple(prev.get(k, 1) for k in rank_fields):
            grouped[se] = c

    if not grouped:
        return None, [], False

    cap = max(1, min(12, int(max_items or 12)))
    ordered = [grouped[k] for k in sorted(grouped.keys())][:cap]
    if latest_primary:
        ordered.insert(0, ordered.pop())  # 主链保留最新集，其余缺集仍按升序补存
    # 同档保留原有补集顺序。候选期限不同时避免队列把短期链接重新推回主位。
    if len({(c.get("_stability", 1), c.get("_tier", 0)) for c in ordered}) > 1:
        preferred = max(ordered, key=lambda c: (*stability_key(c.get("_stability", 1), c["episode"]), c.get("_tier", 0)))
        ordered.insert(0, ordered.pop(ordered.index(preferred)))
    primary = ordered[0]
    if len(ordered) == 1:
        return primary, [], False

    pending = [
        policy.queue_entry(item, now_utc=now_utc, promote=(
            item.get("_stability", 1) >= primary.get("_stability", 1)
            and (item["season"], item["episode"]) > (primary["season"], primary["episode"])
        )) for item in ordered[1:]
    ]
    return primary, pending, False


def _legacy_backfill_preview(preview: SharePreviewBatchItemOut) -> SharePreviewBatchItemOut:
    """旧版首次回填没有扫描状态，须逐个从包内正片确认全部视频，不能用帖子集数补齐。"""
    if (not isinstance(preview, SharePreviewBatchItemOut) or "preview_state" in preview.model_fields_set
            or not preview.ok or not preview.preview_complete or preview.failure_kind or preview.incomplete_reasons
            or not preview.video_count or len(preview.sample_names or ()) != preview.video_count
            or (preview.total_bytes or 0) <= 0 or not preview.latest_video or (preview.latest_video.size or 0) <= 0
            or preview.latest_video.name not in preview.sample_names):
        return preview
    from app.services.share_identify import preview_files
    if len(preview_files(preview)) != preview.video_count:
        return preview
    pairs = {(sn, ep) for sn, ep, _ in preview_episode_files(preview)}
    if (len(pairs) != preview.video_count or len({sn for sn, _ in pairs}) != 1
            or not set(preview.episode_pairs).issubset(pairs) or preview.latest_episode_pair not in (None, max(pairs))):
        return preview
    return preview.model_copy(update={"preview_state": "complete", "episode_pairs": sorted(pairs)})


def _resolve_candidate(
    *,
    suggestion: dict[str, Any],
    preview: SharePreviewBatchItemOut | None,
    fallback_season: int | None,
    tv_seasons: list[dict[str, Any]] | None = None,
    media_type: str = "tv",
    explicit_target_season: int | None = None,
    max_tmdb_season: int | None = None, mapper: EpisodeSlotMapper | None = None, target_title: str = "",
) -> _ResolvedCandidate | None:
    if not is_preview_usable_for_binding(preview):
        return None
    latest = getattr(preview, "latest_video", None)
    title = str(suggestion.get("taskname") or "")
    source = "file_explicit"
    if str(media_type or "").strip().lower() == "movie":
        season, episode = 1, 1
    elif explicit_target_season == 0:
        if is_foreign_explicit_season_candidate([title], 0):
            return None
        season, episode = 0, max(confirmed_special_episodes(preview).values(), default=None)
    elif periods := variety.preview_periods(preview):
        # 只按包内文件取期号。未确认季号继续交门③说明原因，绝不从标题或目标季补齐。
        rows = variety.target_periods(periods, explicit_target_season, variety.period_of(target_title) or variety.period_of(title),
                                      variety.part_of(target_title) or variety.part_of(title))
        row = max(rows or periods, key=lambda r: r.episode)
        season, episode, source = row.season, row.episode, row.season_source
    else:
        names = [*(getattr(preview, "sample_names", None) or ()), getattr(latest, "name", "")]
        if any(names) and all(variety.preview_excluded(preview, n) or variety.uncertain_part(n) for n in names if n):
            return None
        if getattr(preview, "video_count", None) == 1 and not is_main_episode_name(getattr(latest, "name", "") or ""):
            return None
        samples = [name for name in getattr(preview, "sample_names", None) or () if name]
        if (samples and not getattr(preview, "episode_pairs", None)
                and not any(is_main_episode_name(name) for name in [*samples, getattr(latest, "name", "")] if name)):
            return None
        cand_texts = [title, str(getattr(preview, "share_title", "") or ""), *(getattr(preview, "root_dir_names", None) or ()), *samples]
        if is_foreign_explicit_season_candidate(cand_texts, explicit_target_season, max_tmdb_season=max_tmdb_season):
            return None
        title_season, title_episode = _resolve_title_progress(title, tv_seasons=tv_seasons)
        latest_season, latest_episode = _resolve_current_progress(preview, mapper=mapper)
        if mapper:
            title_season, title_episode = mapper.from_name(title, title_season, title_episode)
        season, episode = resolve_explicit_season_candidate_progress(
            title=title, title_season=title_season, title_episode=title_episode,
            latest_season=latest_season, latest_episode=latest_episode, fallback_season=fallback_season,
            preview=preview, explicit_target_season=explicit_target_season, tv_seasons=tv_seasons,
        )
        if mapper and explicit_target_season is not None and season is not None and episode:
            episode = mapper.episode(season, episode)
    if season == 0 and explicit_target_season != 0:
        return None
    if (season is None and source not in {"unconfirmed", "ambiguous"}) or episode is None:
        return None
    size = _pick_int(getattr(latest, "size", None) if latest is not None else None) or 0
    return _ResolvedCandidate(shareurl=str(suggestion.get("shareurl") or "").strip(), taskname=title, datetime_value=str(suggestion.get("datetime") or "").strip(), preview=preview, season=season, episode=int(episode), size=int(size), season_source=source)


def _prepare_suggestion(
    suggestion: dict[str, Any],
    *,
    tv_seasons: list[dict[str, Any]] | None = None,
    explicit_target_season: int | None = None,
    max_tmdb_season: int | None = None,
) -> _PreparedSuggestion | None:
    shareurl = str(suggestion.get("shareurl") or "").strip()
    if not shareurl:
        return None
    title = str(suggestion.get("taskname") or suggestion.get("content") or "").strip()
    if is_foreign_explicit_season_candidate([title], explicit_target_season, max_tmdb_season=max_tmdb_season):
        return None
    season, episode = _resolve_title_progress(title, tv_seasons=tv_seasons)
    season, episode = adjust_multi_season_title_progress(title, season, episode, explicit_target_season=explicit_target_season, tv_seasons=tv_seasons)
    return _PreparedSuggestion(suggestion=suggestion, shareurl=shareurl, taskname=title, datetime_value=str(suggestion.get("datetime") or "").strip(), season=season, episode=episode)


def _pick_suggestions_for_preview(
    suggestions: list[dict[str, Any]],
    *,
    current_season: int | None,
    current_episode: int | None,
    tv_seasons: list[dict[str, Any]] | None = None,
    missing_se: set[tuple[int, int]] | None = None,
    allow_same_episode_higher_quality: bool = False,
    recover_equivalent: bool = False,
    current_resolution_rank: int = 1,
    expected_aired_episodes: int | None = None,
    explicit_target_season: int | None = None,
    max_tmdb_season: int | None = None,
) -> list[dict[str, Any]]:
    current_key = (int(current_season), int(current_episode)) if current_season is not None and current_episode is not None else None
    prepared_items: list[_PreparedSuggestion] = []
    for suggestion in suggestions:
        prepared = _prepare_suggestion(suggestion, tv_seasons=tv_seasons, explicit_target_season=explicit_target_season, max_tmdb_season=max_tmdb_season)
        if prepared is not None:
            prepared_items.append(prepared)

    parsed_candidates: list[_PreparedSuggestion] = []
    same_ep_hq_candidates: list[_PreparedSuggestion] = []
    unknown_candidates: list[_PreparedSuggestion] = []
    for item in prepared_items:
        if item.season is not None and item.episode is not None:
            candidate_key = (int(item.season), int(item.episode))
            if missing_se and any(sn == candidate_key[0] and ep <= candidate_key[1] for sn, ep in missing_se):
                parsed_candidates.append(item)
                continue
            if current_key is not None and candidate_key < current_key:
                continue
            if current_key is not None and candidate_key == current_key:
                if recover_equivalent:
                    parsed_candidates.append(item)
                elif allow_same_episode_higher_quality:
                    cand_rank = detect_resolution_rank(item.taskname)[0]
                    if cand_rank > int(current_resolution_rank or 1):
                        same_ep_hq_candidates.append(item)
                continue
            parsed_candidates.append(item)
        else:
            unknown_candidates.append(item)

    if same_ep_hq_candidates:
        same_ep_hq_candidates.sort(
            key=lambda item: (detect_resolution_rank(item.taskname)[0], _pick_datetime_value(item.datetime_value)),
            reverse=True,
        )

    if parsed_candidates:
        # INV-09: 按 (season, episode) 分档倒序择优，避免单条夸大集数假源（如“全40集”）独占 max() 挤掉全部真实连载源
        tier_map: dict[tuple[int, int], list[_PreparedSuggestion]] = {}
        for item in parsed_candidates:
            if item.season is not None and item.episode is not None:
                tier_map.setdefault((int(item.season), int(item.episode)), []).append(item)
        ordered_tiers = sorted(tier_map, key=lambda key: (key in (missing_se or ()), key), reverse=True)
        for tier_key in ordered_tiers:
            tier_map[tier_key].sort(
                key=lambda item: (detect_resolution_rank(item.taskname)[0], _pick_datetime_value(item.datetime_value)),
                reverse=True,
            )

        top_hq = same_ep_hq_candidates[:3] if (allow_same_episode_higher_quality and same_ep_hq_candidates) else []
        hq_urls = {item.shareurl for item in top_hq}
        primary_budget = max(0, 10 - len(top_hq))

        selected: list[_PreparedSuggestion] = []
        seen_sel_urls: set[str] = set(hq_urls)
        for idx_tier, tier_key in enumerate(ordered_tiers):
            if len(selected) >= primary_budget:
                break
            tier_items = [it for it in tier_map[tier_key] if it.shareurl not in seen_sel_urls]
            if not tier_items:
                continue
            # 若存在明确 TMDB 已播集数上限且该档集数异常远超（疑似假全集/串剧），单档最多占 2 槽，保留名额给真实连载档
            is_outlier_tier = (
                expected_aired_episodes is not None
                and expected_aired_episodes > 0
                and tier_key[1] > max(expected_aired_episodes + 6, expected_aired_episodes * 2)
                and len(ordered_tiers) > 1
            )
            if is_outlier_tier:
                take_limit = min(2, primary_budget - len(selected))
            elif idx_tier == 0 and len(ordered_tiers) > 1 and len(tier_items) < primary_budget:
                take_limit = len(tier_items)
            else:
                take_limit = primary_budget - len(selected)
            for it in tier_items[:take_limit]:
                seen_sel_urls.add(it.shareurl)
                selected.append(it)

        out_items = [item.suggestion for item in selected] + [item.suggestion for item in top_hq]
        if recover_equivalent and unknown_candidates and len(out_items) < 10:
            unknown_candidates.sort(key=lambda item: _pick_datetime_value(item.datetime_value), reverse=True)
            rem_u = min(2, 10 - len(out_items))
            out_items.extend(item.suggestion for item in unknown_candidates[:rem_u])
        return out_items

    if same_ep_hq_candidates:
        return [item.suggestion for item in same_ep_hq_candidates[:10]]

    unknown_candidates.sort(key=lambda item: _pick_datetime_value(item.datetime_value), reverse=True)
    return [item.suggestion for item in unknown_candidates[:3]]


def _invoke_progress(
    on_progress: Any,
    stage: str,
    progress: str | None = None,
    *,
    done: int | None = None,
    total: int | None = None,
) -> None:
    if not callable(on_progress):
        return
    try:
        if done is not None or total is not None:
            try:
                on_progress(stage, progress, done=done, total=total)
                return
            except TypeError as exc:
                logger.debug("on_progress 2-arg fallback: %s", exc)
        on_progress(stage, progress)
    except Exception as exc:
        logger.debug("搜源进度回调异常 stage=%s err=%s", stage, exc)


def _short_share_id(url: str | None) -> str:
    text = str(url or "").strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    seg = text.rsplit("/", 1)[-1] if "/" in text else text
    return (seg or "share")[:8]


def _search_candidates(
    db: Session,
    *,
    names: list[str],
    search_queries: list[str] | None = None,
    allowed_drives: set[str] | None = None,
    on_progress: Any = None,
    deep: int = 0,
    deadline_mono: float | None = None,
    fetch_timeout_s: float = 12.0,
    tmdb_id: int | None = None,
    media_type: str | None = None,
    target_season: int | None = None, tmdb_detail: dict[str, Any] | None = None, read_only: bool = False,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
    from app.services.drive_type_aliases import normalize_drive_type

    scope = _list_enabled_drive_types(db) if allowed_drives is None else allowed_drives
    drives = {dt for dt in (normalize_drive_type(d) for d in scope) if dt}
    if not drives:
        return [], False, {"fetched_total": 0, "kept": 0, "reason": "account_unavailable"}
    query_drive = next(iter(drives)) if len(drives) == 1 else ""
    all_items: list[dict[str, Any]] = []
    db_changed = budget_exhausted = fetch_timeout = all_sources_circuit_open = False
    circuit_open_sources: list[str] = []
    clean_names = [str(x or "").strip() for x in (search_queries or names) if str(x or "").strip()]
    total_kw = max(1, len(clean_names))
    per_fetch_limit_s = max(1.0, min(60.0, float(fetch_timeout_s or 12.0)))
    factory = stability_log.search_session_factory(db)

    def _emit(
        stage: str, progress: str | None = None, *, done: int | None = None, total: int | None = None,
    ) -> None:
        _invoke_progress(on_progress, stage, progress, done=done, total=total)

    def _run_pass(pass_deep: int, *, pass_label: str = "search") -> None:
        nonlocal db_changed, budget_exhausted, fetch_timeout
        mode_tag = "deep" if int(pass_deep) > 0 else "fast"
        for idx, keyword in enumerate(clean_names, start=1):
            # v2.37.1: 多关键词连续检索前插入随机节流抖动，降低带 Cookie 资源站连击风险
            if idx > 1 and os.getenv("XXM_TESTING") != "1":
                pause_s = random.uniform(0.6, 1.2)
                if deadline_mono is not None:
                    rem = remaining_seconds(deadline_mono)
                    if rem <= 1.0:
                        pause_s = 0.0
                    else:
                        pause_s = min(pause_s, max(0.0, rem - 1.0))
                if pause_s > 0:
                    time.sleep(pause_s)
            now_mono = time.monotonic()
            if deadline_mono is not None and now_mono >= deadline_mono:
                budget_exhausted = True
                _emit("search_budget_exhausted", f"检索超预算，已采集 {len(all_items)} 条", done=idx - 1, total=total_kw)
                break
            _emit(
                f"{pass_label}:{keyword[:24]}",
                f"{idx}/{total_kw} 关键词（{mode_tag}）· 正在检索（累计 {len(all_items)} 条）",
                done=idx - 1,
                total=total_kw,
            )
            # T16 (R2-84): 单次 fetch 硬超时 min(总预算 deadline, now + fetch_timeout_s)
            kw_deadline = now_mono + per_fetch_limit_s
            if deadline_mono is not None:
                kw_deadline = min(float(deadline_mono), kw_deadline)
            fetch_res, err_tag = search_batch.fetch_with_budget(
                db, factory, fetch_task_suggestions, run_with_deadline, kw_deadline,
                keyword=keyword, deep=int(pass_deep), drive_type=query_drive or None,
                tmdb_id=tmdb_id, media_type=media_type, season=target_season,
                **({"persist_tokens": False} if read_only and factory else {}))
            if err_tag == "deadline_exceeded" or fetch_res is None:
                after_mono = time.monotonic()
                overall_hit = deadline_mono is not None and after_mono >= float(deadline_mono) - 0.05
                if overall_hit:
                    budget_exhausted = True
                    fetch_timeout = True
                    logger.info(
                        "[shareurl_autoupdate] 检索超预算 keyword=%s mode=%s collected=%s",
                        keyword,
                        mode_tag,
                        len(all_items),
                    )
                    _emit(
                        "search_budget_exhausted",
                        f"检索超预算（单次检索超时），已采集 {len(all_items)} 条",
                        done=idx,
                        total=total_kw,
                    )
                    break
                # 仅单次 fetch 超时：不中断整轮，记 fetch_timeout 并带着已采集结果继续下一词
                fetch_timeout = True
                logger.info(
                    "[shareurl_autoupdate] 单次检索超时（>%.1fs）keyword=%s mode=%s collected=%s",
                    per_fetch_limit_s,
                    keyword,
                    mode_tag,
                    len(all_items),
                )
                _emit(
                    f"{pass_label}:{keyword[:24]}",
                    f"{idx}/{total_kw} 关键词（{mode_tag}）· 单次检索超时，已采集 {len(all_items)} 条",
                    done=idx,
                    total=total_kw,
                )
                continue
            items, changed, _msg = fetch_res
            if changed:
                db_changed = True
            fetched_cnt = 0
            if isinstance(items, list):
                valid_items = expand_suggestions([x for x in items if isinstance(x, dict)])
                fetched_cnt = len(valid_items)
                all_items.extend(valid_items)
            # T16 / R2-81: fetch 返回后立即补一次 emit，done=idx 严格递增并汇报累计采集条数
            _emit(
                f"{pass_label}:{keyword[:24]}",
                f"{idx}/{total_kw} 关键词（{mode_tag}）· 已采集 {len(all_items)} 条（本词 {fetched_cnt} 条）",
                done=idx,
                total=total_kw,
            )

    def _refresh_circuit_open_state() -> None:
        nonlocal all_sources_circuit_open, circuit_open_sources
        try:
            src_rows = ensure_default_sources(db, persist=False) if read_only else ensure_default_sources(db)
            enabled_keys = [k for k, r in src_rows.items() if bool(getattr(r, "enabled", False))]
        except Exception as exc:
            logger.debug("refresh circuit open state skipped: %s", exc)
            enabled_keys = []
        open_keys = [k for k in enabled_keys if outbound_probe_coordinator.is_open(k)[0]]
        circuit_open_sources = sorted(open_keys)
        all_sources_circuit_open = bool(enabled_keys) and len(open_keys) == len(enabled_keys)

    # R2-81: 先走常规快速搜索（可命中 300s 内存缓存，数秒级返回）；无候选且未超时且非全源熔断再补一次 deep=1 深搜
    _run_pass(int(deep), pass_label="search")
    _refresh_circuit_open_state()
    if not all_items and int(deep) == 0 and not budget_exhausted and not fetch_timeout and not all_sources_circuit_open:
        _run_pass(1, pass_label="search_deep")
        _refresh_circuit_open_state()
    _emit("filter", f"正在过滤候选（共采集 {len(all_items)} 条）", done=0, total=len(all_items))
    stats: dict[str, Any] = {
        "keywords": clean_names,
        "allowed_drives": sorted(drives),
        "fetched_total": len(all_items),
        "fetched_samples": [],
        "unique_shareurl_total": 0,
        "skip_non115": 0,
        "skip_drive_mismatch": 0,
        "skip_tmdb_mismatch": 0,
        "kept": 0,
        "limit_reached": False,
        "budget_exhausted": budget_exhausted,
        "fetch_timeout": fetch_timeout,
        "circuit_open_sources": circuit_open_sources,
        "all_sources_circuit_open": all_sources_circuit_open,
        "vector_fallback": [],
    }
    filtered: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    mismatch_pool: list[dict[str, Any]] = []
    for item in all_items:
        shareurl = str(item.get("shareurl") or "").strip()
        if not shareurl or shareurl in seen_urls:
            continue
        stats["unique_shareurl_total"] = int(stats.get("unique_shareurl_total") or 0) + 1
        if len(stats["fetched_samples"]) < 50:
            stats["fetched_samples"].append({
                "url_redacted": redact_share_url_for_log(shareurl),
                "taskname": str(item.get("taskname") or item.get("content") or "").strip(),
                "source": str(item.get("source") or ""), "channel": str(item.get("channel") or ""),
                "datetime": str(item.get("datetime") or "").strip(),
            })
        detected_dt = normalize_drive_type(AdapterRegistry.detect_drive_type(shareurl)) or ""
        if detected_dt not in drives:
            stats["skip_non115"] = int(stats.get("skip_non115") or 0) + 1
            stats["skip_drive_mismatch"] = int(stats.get("skip_drive_mismatch") or 0) + 1
            continue
        title = str(item.get("taskname") or item.get("content") or "").strip()
        conflict = share_identity_conflicts(title, names, tmdb_detail)
        if conflict or not _title_matches_tmdb_names(title, names):
            stats["skip_tmdb_mismatch"] += 1
            if not conflict:
                mismatch_pool.append(item)
            continue
        seen_urls.add(shareurl)
        filtered.append(item)
        stats["kept"] = int(stats.get("kept") or 0) + 1
        if len(filtered) >= 25:
            stats["limit_reached"] = True
            break
    if not filtered and mismatch_pool and is_vector_fallback_enabled():
        pool_titles = [str(x.get("taskname") or x.get("content") or "").strip() for x in mismatch_pool]
        for index, score in vector_recall(pool_titles, names):
            item = mismatch_pool[index]
            shareurl = str(item.get("shareurl") or "").strip()
            if not shareurl or shareurl in seen_urls:
                continue
            seen_urls.add(shareurl)
            filtered.append(item)
            stats["vector_fallback"].append({"url_redacted": redact_share_url_for_log(shareurl), "taskname": pool_titles[index], "score": round(score, 4)})
        stats["kept"] = len(filtered)
        logger.info(
            "[autoupdate] vector_fallback names=%s pool=%s recalled=%s",
            names,
            len(mismatch_pool),
            len(stats["vector_fallback"]),
        )
    return filtered, db_changed, stats


_SEARCH_KW_BRACKET_RE = re.compile(r"(?:（[^）]{0,40}）|\([^)]{0,40}\)|【[^】]{0,40}】|\[[^\]]{0,40}\])")
_SEARCH_KW_SUFFIX_RE = re.compile(r"(?:[\s\-·_]*(?:副本|订阅|测试|备份|test|backup|copy))+$", re.I)


def _clean_search_keyword(raw: str | None) -> str:
    """R2-94: 清洗任务名为可命中的搜源关键词（去括号备注如「（综艺·订阅）」及「- 副本/测试」后缀）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    cleaned = _SEARCH_KW_BRACKET_RE.sub(" ", text)
    cleaned = _SEARCH_KW_SUFFIX_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_·/\\|")
    return cleaned or text


def _search_timeouts(extra, auto_search):
    raw_budget = extra.get("search_budget_s")
    if raw_budget is None:
        raw_budget = auto_search.get("search_budget_s")
    try:
        # T3 / T16: 默认端到端预算 22s（确保单关键词 ≤25s 返回），仍支持 extra.search_budget_s 覆盖
        search_budget_s = max(5.0, min(300.0, float(raw_budget))) if raw_budget is not None else 22.0
    except (TypeError, ValueError):
        search_budget_s = 22.0
    raw_fetch_timeout = auto_search.get("fetch_timeout_s")
    if raw_fetch_timeout is None:
        raw_fetch_timeout = extra.get("fetch_timeout_s")
    try:
        fetch_timeout_s = max(1.0, min(60.0, float(raw_fetch_timeout))) if raw_fetch_timeout is not None else 12.0
    except (TypeError, ValueError):
        fetch_timeout_s = 12.0
    return search_budget_s, fetch_timeout_s


def resolve_drama_shareurl_update(
    db: Session, task: Any, *,
    respect_toggle: bool = True, on_progress: Any = None,
    trigger: str = "scheduler", quality_recheck: bool = False,
    repair_drive: str | None = None, log_update: bool = True,
    transfer_dispatch_fn: Any = None, transfer_reconcile_fn: Any = None,
) -> dict[str, Any]:
    def _beat(stage: str, progress: str | None = None, *, done: int | None = None, total: int | None = None) -> None:
        _invoke_progress(on_progress, stage, progress, done=done, total=total)

    extra = _task_extra(task)
    runner = drama_runner(extra)
    if runner.selected:
        return {"checked": False, "updated": False, "reason": "selected_fids_fixed"}
    if ephemeral.is_linkless_autosource(task, extra):
        if repair_drive or pending_trial(extra):
            return dict(checked=False, updated=False, reason="no_primary_link")
        return ephemeral.resolve(db, task, trigger=trigger, quality=quality_recheck, on_progress=on_progress)
    if repair_gates.manual_search_locked(task) and (repair_drive or trigger != "manual"):
        return {"checked": False, "updated": False, "reason": "manual_search_disabled"}
    if pending_trial(extra):
        return {"checked": False, "updated": False, "reason": "pending_reconcile"}
    if not repair_drive and not is_115_auto_update_task(db, task, respect_toggle=respect_toggle):
        return {"checked": False, "updated": False, "reason": "not_applicable"}

    _beat("prepare", "解析任务与 TMDB 上下文")
    auto_search = get_auto_search_config(task)
    is_generic_auto = runner.automatic or bool(auto_search.get("enabled"))
    soft_probe_triggered = False
    if respect_toggle and trigger not in {"manual", "scheduled_batch"} and is_generic_auto:
        mode = str(auto_search.get("trigger") or "both").strip().lower()
        has_healthy_url = bool(str(getattr(task, "shareurl", "") or "").strip()) and not bool(
            getattr(task, "shareurl_ban", False)
        )
        if mode == "on_missing" and has_healthy_url and not bool(extra.get("auto_update_115_shareurl")):
            return {"checked": False, "updated": False, "reason": "trigger_on_missing_healthy"}
        if mode in {"when_outdated", "both"} and has_healthy_url and not quality_recheck:
            should_skip_caught, caught_reason, soft_probe_triggered = _evaluate_when_outdated_gate(db, task)
            if should_skip_caught:
                return {"checked": False, "updated": False, "reason": caught_reason}
    search_budget_s, fetch_timeout_s = _search_timeouts(extra, auto_search)
    search_deadline_mono = time.monotonic() + search_budget_s
    explicit_kws = [str(x).strip() for x in (extra.get("search_keywords") or auto_search.get("search_keywords") or [])
                    if str(x or "").strip()]
    tmdb_context = _load_tmdb_context(db, task)
    if explicit_kws:
        tmdb_context = _TMDBContext(
            names=_dedupe_preserve_order(explicit_kws),
            detail=tmdb_context.detail if tmdb_context is not None else None,
        )
    elif tmdb_context is None:
        if is_generic_auto or repair_drive:
            fallback_name = _clean_search_keyword(getattr(task, "taskname", ""))
            if not fallback_name:
                return {"checked": False, "updated": False, "reason": "tmdb_context_missing"}
            tmdb_context = _TMDBContext(names=[fallback_name], detail=None)
        else:
            return {"checked": False, "updated": False, "reason": "tmdb_context_missing"}

    old_shareurl = str(getattr(task, "shareurl", "") or "").strip()
    if not old_shareurl and not is_generic_auto:
        return {"checked": False, "updated": False, "reason": "shareurl_empty"}
    binding_snapshot = repair_gates.capture_binding_snapshot(task)

    # F-064 / v3.3.1 (INV-53): 委托 drama_source_reputation 解析账号优先级并支持全局 priority 自动继承
    from app.services import drama_magnet_fallback, drama_source_reputation

    preferred_accounts, pref_acc_to_drive, ordered_pref_drives, drive_priority_bonus = (
        drama_source_reputation.compute_effective_drive_priority_map(db, task, extra)
    )
    magnet_fallback_enabled = extra.get("magnet_fallback_enabled") is True

    allowed_drives: set[str] = set()
    task_drive = _pick_drive_type(db, task)
    if repair_drive:
        allowed_drives = {repair_drive}
        magnet_fallback_enabled = False
    else:
        allowed_drives = runner.drives(task, task_drive, ordered_pref_drives, auto_search)
        if not allowed_drives and not getattr(task, "account_name", None):
            allowed_drives.update(_list_enabled_drive_types(db))
        if not allowed_drives:
            return {"checked": False, "updated": False, "reason": "account_unavailable"}

    search_batch.finish_preparation(db)
    current_preview, current_preview_changed = None, False
    if old_shareurl and not repair_drive and not (runner.automatic and getattr(task, "shareurl_ban", None)):
        _beat("preview_current", "校验当前主链接进度", done=0, total=1)
        cur_budget = min(8.0, max(2.0, remaining_seconds(search_deadline_mono, minimum=2.0)))
        prev_res, prev_err = search_batch.preview_with_budget(
            db, stability_log.search_session_factory(db), _preview_by_shareurl,
            run_with_deadline, old_shareurl, cur_budget)
        if prev_err == "deadline_exceeded" or prev_res is None:
            logger.info("[shareurl_autoupdate] preview_current 超时（>%.1fs）task_id=%s", cur_budget, getattr(task, "id", 0))
        else:
            current_preview_map, current_preview_changed = prev_res
            current_preview = current_preview_map.get(old_shareurl)
            if not getattr(current_preview, "preview_complete", True):
                if not runner.automatic:
                    return {"checked": True, "updated": False, "reason": "preview_incomplete"}
                current_preview = None
        _beat("preview_current", "当前主链接校验完成", done=1, total=1)
    failed, current_tier, observed = stability_log.current_status(db, old_shareurl, getattr(task, "shareurl_ban", None), current_preview)
    current_preview_changed |= observed
    recover = failed or bool(repair_drive and runner.automatic)
    if runner.automatic and (failed or repair_drive or not getattr(current_preview, "ok", False)):
        current_preview = None
    from app.services.monitor_organize.identify_words import get_global_identify_words
    task_global_words = get_global_identify_words(db)
    mapper = EpisodeSlotMapper(tmdb_context.detail)
    current_season, current_episode = _resolve_current_progress(current_preview, global_words=task_global_words, mapper=mapper)
    task_media_type = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower() or "tv"
    saved_pairs: set[tuple[int, int]] = set()
    if task_media_type != "movie":
        saved_pairs = collect_saved_library_pairs(db, task, preferred_accounts, tmdb_context, task_media_type)
        saved_key = resolve_saved_task_progress(db, task, global_words=task_global_words, saved_pairs=saved_pairs)
        if saved_key[1] and (current_season is None or not current_episode or saved_key > (current_season, current_episode)):
            current_season, current_episode = saved_key
    current_label = f"S{current_season:02d}E{current_episode:02d}" if current_episode and current_season is not None else "unknown"
    current_metrics = extract_share_quality_metrics(
        current_preview, shareurl=old_shareurl, fallback_title="" if runner.automatic and not current_preview else str(getattr(task, "taskname", "") or ""),
        season=current_season, episode=current_episode, mapper=mapper,
    )
    if runner.restore_quality(failed or repair_drive):
        stability_log.restore_bound_quality(current_metrics, auto_search)
        current_season, current_episode = current_metrics["season"], current_metrics["episode"]
    allow_downgrade = not (failed or repair_drive) and bool(auto_search.get("allow_downgrade", False))
    tv_seasons = tmdb_context.detail.get("seasons") if isinstance(tmdb_context.detail, dict) else None
    missing_se = policy.missing_slots(saved_pairs, extra)
    healthy = bool(old_shareurl and not failed and not repair_drive and not getattr(task, "shareurl_ban", None)
                   and (not runner.automatic or current_preview))

    search_deep = int(auto_search.get("deep") or 0) if is_generic_auto else 0
    explicit_target_season = target_season = None
    if task_media_type != "movie":
        explicit_target_season = repair_gates.resolve_effective_target_season(task, extract_explicit_target_season(task))
        target_season = explicit_target_season
        if target_season is None:
            target_season = derive_target_season_for_task(db, task, tmdb_detail=tmdb_context.detail)
    season_queries = build_season_aware_search_queries(tmdb_context.names, target_season)
    if magnet_fallback_enabled:
        _, blocked = delivery_eligibility(task, tmdb_details=tmdb_context.detail, target_season=target_season, missing_slots=missing_se)
        magnet_fallback_enabled = not blocked
    search_drives = (allowed_drives | {"magnet"}) if magnet_fallback_enabled else (allowed_drives - {"magnet"})
    search_batch.finish_preparation(db)
    suggestions, suggestions_changed, search_stats = _search_candidates(
        db, names=tmdb_context.names, search_queries=season_queries, allowed_drives=search_drives, on_progress=on_progress,
        deep=1 if repair_drive else search_deep, deadline_mono=search_deadline_mono, fetch_timeout_s=fetch_timeout_s,
        tmdb_id=getattr(task, "tmdb_id", None), media_type=task_media_type, target_season=target_season, tmdb_detail=tmdb_context.detail,
    )

    def finish_search():
        nonlocal current_preview_changed
        if soft_probe_triggered:
            _record_caught_up_probe_timestamp(task, now_utc=datetime.now(timezone.utc))
        if not observed and current_preview is not None:
            current_preview_changed |= stability_log._current_status(
                db, old_shareurl, getattr(task, "shareurl_ban", None), current_preview)[2]

    magnet_suggestions = [s for s in suggestions if str(s.get("drive_type") or "").lower() == "magnet" or str(s.get("shareurl") or "").strip().lower().startswith("magnet:?")]
    def try_magnet():
        if not magnet_fallback_enabled or not magnet_suggestions:
            return None
        return drama_magnet_fallback.try_autoupdate_magnet_fallback_response(
            db, task, enabled=magnet_fallback_enabled, magnet_suggestions=magnet_suggestions,
            current_season=current_season, current_episode=current_episode, missing_se=missing_se, target_season=target_season,
            quality_recheck=quality_recheck, tmdb_detail=tmdb_context.detail, trigger=trigger,
        )

    from app.services.drama_share_repair import undispatchable_backups
    skip = undispatchable_backups(db, task, transfer_dispatch_fn, transfer_reconcile_fn)
    suggestions = [s for s in suggestions if s not in magnet_suggestions
                   and not any(stability_log.same_share(s.get("shareurl"), url) for url in (old_shareurl, *skip))]
    _beat("search_done",
        f"采集 {search_stats.get('fetched_total', 0)} 条 · 命中 {search_stats.get('kept', 0)} 条",
        done=int(search_stats.get("kept") or 0), total=int(search_stats.get("fetched_total") or 0),
    )
    from app.services.drama_candidate_log import CandidateLog
    audit = CandidateLog([suggestion_with_code(item) for item in suggestions])
    if not suggestions:
        mf_resp = try_magnet()
        if mf_resp is not None:
            return mf_resp
        finish_search()
        report = repair_gates.build_whitebox_repair_report(search_stats=search_stats, dispositions=[], replaced=False)
        logger.info("[shareurl_autoupdate] no_candidates task_id=%s outcome=%s", int(getattr(task, "id", 0) or 0), report["outcome_state"])
        if bool(search_stats.get("budget_exhausted")):
            reason_code, progress_msg = "search_budget_exceeded", "检索超预算，暂未找到可更新候选"
        elif bool(search_stats.get("fetch_timeout")):
            reason_code, progress_msg = "fetch_timeout", "单次检索超时，暂未找到可更新候选"
        elif bool(search_stats.get("all_sources_circuit_open")):
            reason_code = "circuit_open"
            open_srcs = ", ".join(search_stats.get("circuit_open_sources") or [])
            progress_msg = f"全部搜索源处于熔断冷却中（{open_srcs}），已快速跳过"
        else:
            reason_code, progress_msg = "no_candidates", "未命中候选"
        return {
            "checked": True, "updated": False, "reason": reason_code,
            "outcome_state": report["outcome_state"], "repair_report": report,
            "candidate_log": audit.detail({}),
            "reason_detail": {
                **search_stats,
                "progress": {
                    "stage": "search_budget_exhausted" if reason_code in {"search_budget_exceeded", "fetch_timeout"} else "search_done",
                    "done": int(search_stats.get("kept") or 0), "total": int(search_stats.get("fetched_total") or 0),
                    "message": progress_msg,
                },
            },
            "db_changed": bool(current_preview_changed or suggestions_changed or soft_probe_triggered),
        }

    allow_same_ep_hq = bool(quality_recheck)
    if not allow_same_ep_hq:
        try:
            from app.services.drama_quality_policy import resolve_effective_quality_policy
            from app.services.system_settings import get_drama_quality_policy

            tmdb_genres_q = tmdb_context.detail.get("genres") if isinstance(tmdb_context.detail, dict) else None
            eff_qp_cur = resolve_effective_quality_policy(get_drama_quality_policy(db), task_or_data=task, tmdb_genres=tmdb_genres_q)
            allow_same_ep_hq = bool(eff_qp_cur.enabled and eff_qp_cur.mode != "fast")
        except Exception as qp_exc:
            logger.debug("resolve_drama_shareurl_update quality policy lookup skipped: %s", qp_exc)

    if runner.automatic and explicit_target_season is None:
        explicit_target_season = target_season
    max_tmdb_season = extract_max_tmdb_season(tv_seasons if isinstance(tv_seasons, list) else None) if task_media_type != "movie" else None
    expected_aired_eps = estimate_expected_aired_episodes(tmdb_context.detail if tmdb_context is not None else None, media_type=task_media_type)
    emergency_repair = bool(failed or repair_drive or not old_shareurl)
    dead_urls = list_invalid_shareurls(db, shareurls=[str(s.get("shareurl") or "") for s in suggestions])
    rep_channels = drama_source_reputation.load_reputation(db).get("channels") or {}
    sched_plan = repair_gates.schedule_preview_candidates(
        db, suggestions, dead_urls=dead_urls,
        rate_limited_drives=repair_gates.collect_rate_limited_drives(allowed_drives),
        reputation_channels=rep_channels, current_season=current_season, current_episode=current_episode,
        missing_se=missing_se, tv_seasons=tv_seasons if isinstance(tv_seasons, list) else None,
        allow_same_episode_higher_quality=allow_same_ep_hq,
        recover_equivalent=recover or (missing_se is None and current_metrics["files"] == 1),
        emergency_repair=emergency_repair, current_resolution_rank=int(current_metrics.get("resolution_rank") or 1),
        explicit_target_season=explicit_target_season, max_tmdb_season=max_tmdb_season,
        budget=repair_gates.resolve_schedule_budget_for_task(auto_search, emergency_repair=emergency_repair),
    )
    preview_suggestions = sched_plan.selected
    if not preview_suggestions:
        mf_resp = try_magnet()
        if mf_resp is not None:
            return mf_resp
        finish_search()
        report = repair_gates.build_whitebox_repair_report(
            search_stats=search_stats, dispositions=list(sched_plan.pre_dispositions),
            replaced=False, has_unpreviewed=sched_plan.has_unpreviewed_candidates,
        )
        logger.info("[shareurl_autoupdate] no_better_candidate_before_preview task_id=%s outcome=%s", int(getattr(task, "id", 0) or 0), report["outcome_state"])
        return {
            "checked": True, "updated": False, "reason": "no_better_candidate",
            "outcome_state": report["outcome_state"], "repair_report": report,
            "has_unpreviewed_candidates": sched_plan.has_unpreviewed_candidates,
            "current_season": current_season, "current_episode": current_episode,
            "candidate_log": audit.detail({}),
            "reason_detail": {"search": search_stats, "suggestions": len(suggestions), "outcome_state": report["outcome_state"]},
            "db_changed": bool(current_preview_changed or suggestions_changed or soft_probe_triggered),
        }

    preview_suggestions = [dict(suggestion_with_code(item)) for item in preview_suggestions]
    candidate_urls = [item["shareurl"] for item in preview_suggestions]
    total_candidates = len(candidate_urls)
    _beat("preview:init", f"校验候选 0/{total_candidates}", done=0, total=total_candidates)
    remaining_budget_s = max(2.0, min(float(search_budget_s), search_deadline_mono - time.monotonic()))
    search_batch.finish_preparation(db)
    preview_map, preview_changed = _preview_by_shareurl(
        db, candidate_urls,
        on_progress=lambda done, total, url: _beat(
            f"preview:{_short_share_id(url)}", f"校验候选 {done}/{total}", done=done, total=total,
        ),
        max_workers=6, per_item_timeout_s=min(5.0, remaining_budget_s), total_budget_s=remaining_budget_s,
    )
    preview_changed |= _drill_collections(db, preview_suggestions, preview_map, tmdb_context.names, audit, search_deadline_mono)
    if not old_shareurl and runner.automatic and task_media_type == "tv":
        preview_map = {url: _legacy_backfill_preview(item) for url, item in preview_map.items()}
    checked_candidates = []
    new_shareurl = ""
    best_suggestion: dict[str, Any] | None = None
    best: _ResolvedCandidate | None = None
    best_key: tuple[int, ...] | None = None
    best_diff: dict[str, Any] | None = None
    passing_queue_candidates: list[dict[str, Any]] = []
    downgrade_blocked_diffs: list[dict[str, Any]] = []
    content_mismatch_blocked: list[dict[str, Any]] = []
    preview_dispositions: dict[str, dict[str, Any]] = {}
    preview_stats: dict[str, Any] = {
        "preview_candidates": len(preview_suggestions), "resolved_candidates": 0,
        "skip_unpreviewable": 0, "skip_expiring": 0, "skip_content_mismatch": 0,
        "skip_not_higher": 0, "skip_downgrade": 0, "unpreviewed_candidates": sched_plan.unpreviewed_count,
    }

    identity = repair_gates.SearchIdentityVerifier(db, getattr(task, "tmdb_id", None),
        allow_ai=bool(extra.get("ai_fallback_enabled")), deadline_mono=search_deadline_mono)
    for suggestion in preview_suggestions:
        shareurl = str(suggestion.get("shareurl") or "").strip()
        if not shareurl or shareurl == old_shareurl:
            continue
        ch_key = drama_source_reputation.extract_channel_key(suggestion)
        url_red = redact_share_url_for_log(shareurl)
        preview = preview_map.get(shareurl)
        audit.preview(shareurl, preview)
        stability = share_stability(preview)
        if stability < 0 and getattr(preview, "ok", False):
            preview_stats["skip_expiring"] += 1
            preview_dispositions[shareurl] = {"url_redacted": url_red, "channel_key": ch_key, "disposition": "downgrade_blocked", "reason": "分享即将过期"}
            continue
        candidate = _resolve_candidate(
            suggestion=suggestion, preview=preview, fallback_season=current_season, target_title=getattr(task, "taskname", "") or "",
            tv_seasons=tv_seasons if isinstance(tv_seasons, list) else None, media_type=task_media_type,
            explicit_target_season=explicit_target_season, max_tmdb_season=max_tmdb_season, mapper=mapper,
        )
        if candidate is None:
            if is_preview_usable_for_binding(preview):
                audit.rows[shareurl].update(stopped_stage="candidate_resolution", reason_code="no_matching_primary",
                                            reason_text="未能确认目标特别篇（S00），未自动换链" if explicit_target_season == 0 else "未找到可用于目标季的正片证据")
            preview_stats["skip_unpreviewable"] = int(preview_stats.get("skip_unpreviewable") or 0) + 1
            p_msg = str(getattr(preview, "message", "") or "") if preview is not None else "预览无响应"
            if is_preview_usable_for_binding(preview):
                disp_k, disp_r = "identity_mismatch", "分享目录内无匹配目标正片或季集不符"
            else:
                attr = classify_share_failure(p_msg)
                disp_k = (
                    "confirmed_invalid" if preview_link_status(preview) == "invalid"
                    else "unverified_rate_limited" if attr.is_rate_limited
                    else "identity_mismatch" if attr.is_content_defect
                    else "unverified_transient"
                )
                disp_r = attr.user_label
            preview_dispositions[shareurl] = {"url_redacted": url_red, "channel_key": ch_key, "disposition": disp_k, "reason": disp_r}
            continue
        preview_stats["resolved_candidates"] = int(preview_stats.get("resolved_candidates") or 0) + 1

        cand_metrics = extract_share_quality_metrics(
            candidate.preview, shareurl=candidate.shareurl, fallback_title=candidate.taskname,
            season=candidate.season, episode=candidate.episode,
            updated_ts=_pick_datetime_value(candidate.datetime_value), mapper=mapper,
        )
        _title_sn, title_ep = _resolve_title_progress(candidate.taskname, tv_seasons=tv_seasons if isinstance(tv_seasons, list) else None)
        preview_ep = preview_max_episode(candidate.preview, explicit_target_season if explicit_target_season is not None else candidate.season, mapper)
        cand_expected_eps = estimate_expected_aired_episodes(
            tmdb_context.detail if tmdb_context is not None else None, title_episode=title_ep, media_type=task_media_type,
        )
        _item_bucket = str(suggestion.get("_schedule_bucket") or sched_plan.selected_buckets.get(shareurl) or sched_plan.selected_buckets.get(canonical_share_key(shareurl)) or "").strip()
        content_check, id_check = identity.verify_candidate(
            actual_video_count=int(cand_metrics.get("files") or 0), actual_max_episode=preview_ep,
            tmdb_names=tmdb_context.names, tmdb_detail=tmdb_context.detail,
            suggestion_title=candidate.taskname, preview=candidate.preview,
            expected_season=explicit_target_season, candidate_season=candidate.season,
            candidate_episode=candidate.episode, media_type=task_media_type,
            claimed_episode=title_ep, expected_aired_episodes=expected_aired_eps, mapper=mapper, target_year=work_year(tmdb_context.detail),
            from_unknown_bucket=(_item_bucket == "unknown"), target_title=getattr(task, "taskname", "") or "",
        )
        checked_candidates.append((suggestion, candidate, cand_metrics, cand_expected_eps, preview_ep, content_check, id_check))

    # 所有远程识别结束后再写入稳定性和频道记录，避免持有写锁等待网络。
    finish_search()
    require_binding = not old_shareurl and needs_initial_account(db, task, extra)
    for rep_ck in sched_plan.reprobe_channels:
        drama_source_reputation.record_channel_reprobe(db, channel_key=rep_ck)
    tiers = stability_log.observe_previews(db, preview_suggestions, preview_map)
    preview_changed |= bool(tiers)
    for suggestion, candidate, cand_metrics, cand_expected_eps, preview_ep, content_check, id_check in checked_candidates:
        shareurl, preview = candidate.shareurl, candidate.preview
        ch_key, url_red = drama_source_reputation.extract_channel_key(suggestion), redact_share_url_for_log(shareurl)
        stability = share_stability(preview)
        audit.gate(shareurl, candidate.season_source, id_check)
        if content_check.blocked or not id_check.verified:
            # 同时保留已知健康主链的降级诊断，但绝不让质量判断覆盖门③结论。
            if healthy and explicit_target_season is None and not content_check.blocked:
                _, quality_reason, quality_diff = evaluate_share_candidate_upgrade(
                    current_metrics, cand_metrics, allow_downgrade=allow_downgrade, healthy_main=True,
                )
                if quality_reason == "skip_downgrade":
                    downgrade_blocked_diffs.append(quality_diff)
            if id_check.failure_kind == "transient_error":
                preview_dispositions[shareurl] = dict(url_redacted=url_red, channel_key=ch_key, disposition="unverified_transient", reason=id_check.reason_message)
                continue
            preview_stats["skip_content_mismatch"] += 1
            defect_reason = content_check.reason or id_check.reason_code or "content_mismatch"
            if id_check.failure_kind == "confirmed_conflict" or id_check.conflict:
                repair_gates.record_merged_channel_outcomes(db, suggestion, success=False, reason=defect_reason, share_key_id=canonical_share_key(shareurl), fallback_channel_key=ch_key)
            content_mismatch_blocked.append({
                "url_redacted": url_red, "taskname": candidate.taskname,
                "share_title": getattr(candidate.preview, "share_title", None),
                "files": int(cand_metrics.get("files") or 0), "preview_ep": preview_ep, "reason": defect_reason,
            })
            preview_dispositions[shareurl] = {"url_redacted": url_red, "channel_key": ch_key, "disposition": "identity_mismatch", "reason": id_check.reason_message}
            continue

        tier = tiers.get(shareurl, 0)
        fills_gap = bool(missing_se and missing_se.intersection(cand_metrics["episode_pairs"]))
        should_switch, eval_reason, eval_diff = evaluate_share_candidate_upgrade(
            current_metrics, cand_metrics, allow_downgrade=allow_downgrade,
            recover_equivalent=recover,
            missing_se=missing_se, expected_episodes=cand_expected_eps, media_type=task_media_type, healthy_main=healthy,
        )
        if should_switch and not fills_gap and not failed and candidate.season == current_season and stability_log.protects_current(
            current_preview, current_tier, preview, tier, candidate.episode - int(current_episode or 0),
        ):
            preview_stats["skip_expiring"] += 1
            preview_dispositions[shareurl] = {"url_redacted": url_red, "channel_key": ch_key, "disposition": "downgrade_blocked", "reason": "低稳定度链接不替换健康长期主链"}
            continue
        queue_only = eval_reason == "queue_episode"
        if not should_switch and not queue_only:
            if eval_reason == "skip_downgrade":
                preview_stats["skip_downgrade"] = int(preview_stats.get("skip_downgrade") or 0) + 1
                downgrade_blocked_diffs.append(eval_diff)
                preview_dispositions[shareurl] = {"url_redacted": url_red, "channel_key": ch_key, "disposition": "downgrade_blocked", "reason": str(eval_diff.get("reason") or "画质或完整度降级")}
            else:
                preview_stats["skip_not_higher"] = int(preview_stats.get("skip_not_higher") or 0) + 1
                preview_dispositions[shareurl] = {"url_redacted": url_red, "channel_key": ch_key, "disposition": "not_higher", "reason": str(eval_diff.get("reason") or "不优于当前主链")}
            continue
        preview_dispositions[shareurl] = {"url_redacted": url_red, "channel_key": ch_key, "disposition": "queued" if queue_only else "candidate_verified", "reason": "已通过身份核验，待择优"}
        cand_files = int(cand_metrics.get("files") or 0)
        cand_bytes = int(cand_metrics.get("bytes") or candidate.size)
        cand_dt = str(AdapterRegistry.detect_drive_type(candidate.shareurl) or "").strip().lower()
        cand_drive_rank = int(drive_priority_bonus.get(cand_dt, 0))
        # D3 (v2.61.2): 集数一致度与标题/目录正相关度优先于原始文件数，防多文件异剧碾压刚开播真源
        expiry_key = stability_key(stability, candidate.episode)
        if not old_shareurl:
            min_expected = max(3, int(candidate.episode * 0.3)) if candidate.episode >= 6 else 1
            coverage_ok = 1 if (cand_files == 0 or cand_files >= min_expected) else 0
            season_match_boost = int(explicit_target_season is not None and candidate.season == explicit_target_season)
            sort_key = (
                season_match_boost, coverage_ok, stability, tier, int(content_check.episode_consistency_score), cand_drive_rank,
                int(content_check.relevance_score), int(cand_metrics.get("resolution_rank") or 1),
                cand_files, cand_bytes, int(candidate.season), int(candidate.episode), _pick_datetime_value(candidate.datetime_value),
            )
        else:
            sort_key = (
                int(candidate.season), *expiry_key, tier,
                int(content_check.episode_consistency_score), cand_drive_rank, int(content_check.relevance_score),
                int(cand_metrics.get("resolution_rank") or 1), cand_files, cand_bytes, _pick_datetime_value(candidate.datetime_value),
            )
        binding_url, pwd = rewrite_share_subdir_url_preserving_code(
            candidate.shareurl, suggestion.get("share_pwd"), getattr(candidate.preview, "resolved_pdir_fid", None),
        )
        cross_drive = old_shareurl and cand_dt != AdapterRegistry.detect_drive_type(old_shareurl)
        if ((cross_drive and (queue_only or backup_error(db, task, binding_url)))
                or (require_binding and not matching_account(db, task, cand_dt, extra))):
            preview_dispositions[shareurl]["disposition"] = "account_unavailable"
            continue
        if should_switch and (best_key is None or sort_key > best_key):
            best = candidate
            best_suggestion, new_shareurl = suggestion, binding_url
            best_key = sort_key
            best_diff = eval_diff
        # 分段可作为候选绑定的证据，不能按整集键进入自动补集队列。
        if (cross_drive or candidate.season == 0 or any(row.part for row in variety.preview_periods(candidate.preview))
                or any(variety.part_of(n) for n in getattr(candidate.preview, "sample_names", ()) or () if n)
                or variety.part_of(getattr(getattr(candidate.preview, "latest_video", None), "name", "") or "")):
            continue
        passing_queue_candidates.append(
            {
                "url": binding_url, "passcode": pwd, "_suggestion": suggestion, "_stability": stability, "_tier": tier,
                "season": int(candidate.season), "episode": int(candidate.episode),
                "title": candidate.taskname, "files": cand_files,
                "resolution_rank": int(cand_metrics.get("resolution_rank") or 1),
                "bytes": cand_bytes,
                "health_score": int(content_check.episode_consistency_score) + cand_drive_rank,
                "_candidate": candidate, "_diff": eval_diff,
            }
        )

    log_detail = audit.detail(preview_dispositions)
    pending = []
    if task_media_type != "movie" and passing_queue_candidates:
        protect = policy.protect_bundle(current_metrics["files"], 1, healthy=healthy, media_type=task_media_type)
        baseline = (current_season, current_episode) if current_season is not None and current_episode else None
        q_primary, q_pending, full_pack_won = build_pending_episode_share_queue(
            [item for item in passing_queue_candidates if not protect or item["files"] == 1],
            library_existing_episodes=saved_pairs, missing_se=missing_se, baseline_se=baseline,
            latest_primary=bool(old_shareurl and task_drive == "115"),
        )
        if protect and q_primary:
            pending = [policy.queue_entry(q_primary), *q_pending]
            if best is None:
                stability_log.bind_preview(db, q_primary["url"], q_primary["_candidate"].preview, q_primary["_suggestion"])
                merge_task_extra_fields(task, lambda ex: policy.merge_queue(ex, pending, protect=True), db=db)
                if log_update and not repair_drive:
                    from app.services import operation_logs

                    operation_logs.write_operation_log(
                        db, module="drama_auto_search", action="queued_episode", status="success", trigger=trigger,
                        target_type="task", target_id=str(task.id), target_name=task.taskname,
                        summary="已将单集加入补存队列，保留合集主链",
                        detail={**log_detail, "reason": "queued_episode", "queued": True, "queued_count": len(pending)},
                    )
                return dict(checked=True, updated=False, queued=True, reason="queued_episode", db_changed=True, candidate_log=log_detail)
        elif (not full_pack_won and q_primary and q_pending and best
              and q_primary["_stability"] >= share_stability(best.preview)):
            best = q_primary["_candidate"]
            best_suggestion, new_shareurl = q_primary["_suggestion"], q_primary["url"]
            best_diff, pending = q_primary["_diff"], q_pending

    if best is None:
        mf_resp = try_magnet()
        if mf_resp is not None:
            return mf_resp
        if downgrade_blocked_diffs or content_mismatch_blocked:
            report = repair_gates.build_whitebox_repair_report(
                search_stats=search_stats,
                dispositions=[*sched_plan.pre_dispositions, *preview_dispositions.values()],
                replaced=False, has_unpreviewed=sched_plan.has_unpreviewed_candidates,
            )
            detail = {"search": search_stats, "preview": preview_stats, "outcome_state": report["outcome_state"]}
            if downgrade_blocked_diffs:
                reason = "skip_downgrade"
                detail["diff"] = downgrade_blocked_diffs[0]
                summary = downgrade_summary(detail["diff"].get("reason"))
            else:
                reason = "skip_content_mismatch"
                detail["blocked_samples"] = content_mismatch_blocked[:5]
                summary = "分享内容与剧集不符，已跳过"
            if log_update and not repair_drive:
                try:
                    from app.services import operation_logs

                    operation_logs.write_operation_log(
                        db, module="drama_auto_search", action=reason, status="skipped", trigger=trigger,
                        target_type="task", target_id=str(getattr(task, "id", "") or ""),
                        target_name=str(getattr(task, "taskname", "") or ""), summary=summary,
                        detail={**log_detail, "blocked_count": len(downgrade_blocked_diffs or content_mismatch_blocked)},
                    )
                except Exception as exc:
                    logger.warning("写入 %s 运行日志失败 task_id=%s err=%s", reason, getattr(task, "id", None), exc)
            return {
                "checked": True, "updated": False, "reason": reason,
                "outcome_state": report["outcome_state"], "repair_report": report,
                "has_unpreviewed_candidates": sched_plan.has_unpreviewed_candidates,
                "current_season": current_season, "current_episode": current_episode,
                "reason_detail": detail, "candidate_log": log_detail,
                **({"diff": detail["diff"]} if "diff" in detail else {}),
                "db_changed": bool(current_preview_changed or suggestions_changed or preview_changed),
            }

        report = repair_gates.build_whitebox_repair_report(
            search_stats=search_stats,
            dispositions=[*sched_plan.pre_dispositions, *preview_dispositions.values()],
            replaced=False, has_unpreviewed=sched_plan.has_unpreviewed_candidates,
        )
        logger.info("[shareurl_autoupdate] no_better_candidate_after_preview task_id=%s outcome=%s", int(getattr(task, "id", 0) or 0), report["outcome_state"])
        if bool(search_stats.get("budget_exhausted")):
            reason_code = "search_budget_exceeded"
        elif bool(search_stats.get("fetch_timeout")):
            reason_code = "fetch_timeout"
        else:
            reason_code = "no_better_candidate"
        if log_update and not repair_drive:
            audit.log_skipped(db, task, trigger, reason_code, log_detail)
        return {
            "checked": True, "updated": False, "reason": reason_code,
            "outcome_state": report["outcome_state"], "repair_report": report,
            "has_unpreviewed_candidates": sched_plan.has_unpreviewed_candidates,
            "current_season": current_season, "current_episode": current_episode,
            "candidate_log": log_detail,
            "reason_detail": {"search": search_stats, "preview": preview_stats, "outcome_state": report["outcome_state"]},
            "db_changed": bool(current_preview_changed or suggestions_changed or preview_changed or soft_probe_triggered),
        }

    if not new_shareurl or new_shareurl == old_shareurl:
        return dict(checked=True, updated=False, reason="same_shareurl",
                    current_season=current_season, current_episode=current_episode,
                    db_changed=bool(current_preview_changed or suggestions_changed or preview_changed or soft_probe_triggered))

    win_dt = str(AdapterRegistry.detect_drive_type(new_shareurl) or "").strip().lower()
    if old_shareurl and win_dt != AdapterRegistry.detect_drive_type(old_shareurl):
        result = stage_backup(db, task, new_shareurl, failed or getattr(task, "shareurl_ban", None))
        result["candidate_log"] = log_detail
        result["db_changed"] = bool(result.get("db_changed") or current_preview_changed or suggestions_changed
                                    or preview_changed or soft_probe_triggered)
        return result
    matched_acc = None
    if require_binding or win_dt in pref_acc_to_drive.values():
        matched_acc = matching_account(db, task, win_dt, extra)
        if require_binding and not matched_acc:
            return dict(checked=True, updated=False, reason="no_usable_account",
                        db_changed=bool(current_preview_changed or suggestions_changed or preview_changed or soft_probe_triggered))
    switch_diff = dict(best_diff or {})
    switch_diff["new"] = {**switch_diff.get("new", {}), "shareurl": new_shareurl}
    switch_diff["switched_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    ok_lock, lock_reason = repair_gates.verify_binding_lock_before_switch(
        db, task, binding_snapshot, automatic=bool(repair_drive or trigger != "manual"),
    )
    if not ok_lock:
        report = repair_gates.build_whitebox_repair_report(
            search_stats=search_stats,
            dispositions=[*sched_plan.pre_dispositions, *preview_dispositions.values()],
            replaced=False, has_unpreviewed=sched_plan.has_unpreviewed_candidates, conflict_detected=True,
        )
        logger.info("[shareurl_autoupdate] binding_conflict task_id=%s reason=%s", int(getattr(task, "id", 0) or 0), lock_reason)
        return {
            "checked": True, "updated": False, "reason": lock_reason, "conflict_detected": True,
            "outcome_state": report["outcome_state"], "repair_report": report,
            "current_season": current_season, "current_episode": current_episode,
            "db_changed": bool(current_preview_changed or suggestions_changed or preview_changed or soft_probe_triggered),
        }

    from app.services.drama_writer_scope import guard_link_destination, finalize_link_destination
    guard_link_destination(db, task)
    transfer_ready, blocked_transfer_resp = repair_gates.check_transfer_ready_before_switch(
        db, task, extra=extra, new_shareurl=new_shareurl, transfer_dispatch_fn=transfer_dispatch_fn,
        transfer_reconcile_fn=transfer_reconcile_fn, search_stats=search_stats,
        dispositions=[*sched_plan.pre_dispositions, *preview_dispositions.values()],
        has_unpreviewed=sched_plan.has_unpreviewed_candidates, current_season=current_season, current_episode=current_episode,
    )
    if blocked_transfer_resp is not None:
        return {**blocked_transfer_resp, "candidate_log": log_detail}

    replace_active_link(db, task, new_shareurl, mark_old_invalid=failed, source="repair" if repair_drive or not is_generic_auto else "auto_search")
    stability_log.bind_preview(db, new_shareurl, best.preview, best_suggestion)
    if best_suggestion:
        repair_gates.record_merged_channel_outcomes(db, best_suggestion, success=True, share_key_id=canonical_share_key(new_shareurl), skip_channel_key=drama_source_reputation.extract_channel_key(best_suggestion))
    if best.shareurl in preview_dispositions:
        preview_dispositions[best.shareurl]["disposition"] = "replaced"
        preview_dispositions[best.shareurl]["reason"] = "已验明身份并切换为主链接"
    old_destination = task.account_name, task.savepath
    if matched_acc:
        task.account_name = matched_acc
    savepath_reanchored = False
    reanchored_savepath = str(task.savepath or "").strip()
    if win_dt:
        try:
            savepath_reanchored, reanchored_savepath, reanchor_reason = reanchor_task_savepath_for_drive(
                db, task, target_drive_type=win_dt, target_account_name=task.account_name)
            if savepath_reanchored and reanchor_reason:
                switch_diff["savepath_reanchored"] = {"path": reanchored_savepath, "reason": reanchor_reason}
        except Exception as reanchor_exc:
            logger.debug("savepath_reanchor skipped task_id=%s err=%s", getattr(task, "id", None), reanchor_exc)
    finalize_link_destination(db, task)
    if task_media_type == "movie" and old_destination != (task.account_name, task.savepath):
        from app.services.tasks import clear_transfer_history
        clear_transfer_history(task)
    stage_state = repair_gates.build_repair_stage_state(
        candidate_found=True, resource_ready=transfer_ready, binding_switched=True, library_verified=False,
        detail={"url_redacted": redact_share_url_for_log(new_shareurl), "season": best.season, "episode": best.episode},
    )
    try:
        def _apply_switch_extra(updated_extra: dict[str, Any]) -> None:
            as_cfg = dict(updated_extra.get("auto_search") or {}) if isinstance(updated_extra.get("auto_search"), dict) else {}
            as_cfg["last_switch_diff"] = switch_diff
            as_cfg["repair_state"] = stage_state
            updated_extra["auto_search"] = as_cfg
            record_active_link_episode_hint(updated_extra, new_shareurl=new_shareurl, switch_diff=switch_diff)
            if healthy and task_media_type != "movie" and win_dt == AdapterRegistry.detect_drive_type(old_shareurl):
                pending.extend(policy.retain_untransferred_single(current_metrics, saved_pairs, extra))
            policy.merge_queue(updated_extra, pending, protect=switch_diff["new"].get("files", 0) >= 3)

        merge_task_extra_fields(task, _apply_switch_extra, db=db)
    except Exception as exc:
        logger.debug("保存 last_switch_diff 失败 task_id=%s err=%s", getattr(task, "id", None), exc)
    if log_update and not repair_drive:
        try:
            from app.services import operation_logs

            operation_logs.write_operation_log(
                db, module="drama_auto_search", action="update_shareurl", status="success", trigger=trigger,
                target_type="task", target_id=str(task.id), target_name=str(task.taskname or ""),
                summary=f"已换用新链接，更新至第{best.season}季第{best.episode}集",
                detail={
                    **audit.detail(preview_dispositions),
                    "season": best.season, "episode": best.episode, "drives": sorted(allowed_drives), "stage": "binding_switched",
                },
            )
        except Exception as exc:
            logger.debug("写入 update_shareurl 运行日志失败 task_id=%s err=%s", getattr(task, "id", None), exc)
    logger.info(
        "[shareurl_autoupdate] task_id=%s old=%s new=%s current=%s next=S%sE%s",
        int(getattr(task, "id", 0) or 0), redact_share_url_for_log(old_shareurl), redact_share_url_for_log(new_shareurl),
        current_label, str(best.season), str(best.episode),
    )
    report = repair_gates.build_whitebox_repair_report(
        search_stats=search_stats, dispositions=[*sched_plan.pre_dispositions, *preview_dispositions.values()],
        replaced=True, has_unpreviewed=sched_plan.has_unpreviewed_candidates, library_verified=False,
    )
    return {
        "candidate_log": audit.detail(preview_dispositions),
        "checked": True, "updated": True, "old_shareurl": old_shareurl, "new_shareurl": new_shareurl,
        "current_season": current_season, "current_episode": current_episode,
        "season": best.season, "episode": best.episode, "size": best.size, "taskname": best.taskname,
        "savepath": reanchored_savepath, "savepath_reanchored": savepath_reanchored, "diff": switch_diff,
        "outcome_state": report["outcome_state"], "repair_report": report,
        "stage": stage_state["stage"], "repair_state": stage_state, "library_verified": False,
        "db_changed": True,
    }


DEFAULT_AUTO_SEARCH_MIN_INTERVAL_MINUTES = 180
MAX_AUTO_SEARCH_MIN_INTERVAL_MINUTES = 10080


def _resolve_auto_search_interval_minutes(cfg: dict[str, Any]) -> int:
    """解析任务级自动搜源巡检冷却间隔（分钟）：默认 180 分钟（3 小时），0 表示跟随全局 15 分钟每次巡检。"""
    raw = cfg.get("min_interval_minutes")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_AUTO_SEARCH_MIN_INTERVAL_MINUTES
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_AUTO_SEARCH_MIN_INTERVAL_MINUTES
    if val <= 0:
        return 0
    return max(15, min(MAX_AUTO_SEARCH_MIN_INTERVAL_MINUTES, val))


def _is_in_auto_search_cooldown(
    cfg: dict[str, Any],
    *,
    now_utc: datetime,
    override_interval_minutes: int | None = None,
) -> tuple[bool, int]:
    """检查已有正常链接的常规巡检是否仍处于冷却窗口内，返回 (in_cooldown, remaining_minutes)。"""
    interval_minutes = (
        int(override_interval_minutes)
        if override_interval_minutes is not None
        else _resolve_auto_search_interval_minutes(cfg)
    )
    if interval_minutes <= 0:
        return False, 0
    last_dt = policy.parse_iso_utc(cfg.get("last_auto_search_at"))
    if last_dt is None:
        return False, 0
    elapsed_seconds = (now_utc - last_dt).total_seconds()
    interval_seconds = interval_minutes * 60
    if elapsed_seconds < 0:
        return False, 0
    if elapsed_seconds < interval_seconds:
        remaining = max(1, int((interval_seconds - elapsed_seconds + 59) // 60))
        return True, remaining
    return False, 0


def _task_needs_quality_recheck(
    db: Session,
    task: Any,
    *,
    global_policy: dict[str, Any],
    now_utc: datetime,
) -> tuple[bool, str, bool]:
    from app.models.tmdb_media_cache import TMDBMediaCache
    from app.services.drama_quality_policy import (
        QUALITY_LABEL_TO_RANK,
        normalize_quality_state,
        prune_quality_state,
        resolve_effective_quality_policy,
    )
    from app.services.library_episode_dedup import collect_library_existing_episodes_detailed

    extra = _task_extra(task)
    tmdb_genres: Any = None
    tmdb_series_title: str | None = None
    tid_q = int(getattr(task, "tmdb_id", 0) or 0)
    mt_q = str(getattr(task, "tmdb_media_type", "") or "").strip().lower()
    if tid_q > 0 and mt_q in ("tv", "movie"):
        raw_tp = (
            db.execute(
                select(TMDBMediaCache.payload_json)
                .where(TMDBMediaCache.media_type == mt_q, TMDBMediaCache.tmdb_id == tid_q)
                .order_by(TMDBMediaCache.updated_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        if raw_tp:
            try:
                parsed_tp = json.loads(raw_tp)
                if isinstance(parsed_tp, dict):
                    tmdb_genres = parsed_tp.get("genres")
                    raw_title = parsed_tp.get("name") if mt_q == "tv" else parsed_tp.get("title")
                    if not raw_title:
                        raw_title = parsed_tp.get("name") or parsed_tp.get("title")
                    tmdb_series_title = str(raw_title or "").strip() or None
            except (TypeError, ValueError) as exc:
                logger.debug("_task_needs_quality_recheck parse tmdb payload skipped: %s", exc)

    eff_qp = resolve_effective_quality_policy(global_policy, task_or_data=task, tmdb_genres=tmdb_genres)
    if not eff_qp.enabled or eff_qp.mode == "fast":
        return False, "quality_policy_inactive", False

    q_state = prune_quality_state(normalize_quality_state(extra.get("quality_state")), now_utc=now_utc)
    unavailable_hint = bool(q_state.get("high_quality_unavailable_hint"))
    pending = q_state.get("pending_episodes") or {}
    if pending:
        return True, f"quality_pending:{len(pending)}", unavailable_hint

    if eff_qp.mode in ("upgrade", "wait_then_upgrade"):
        cutoff_rank = QUALITY_LABEL_TO_RANK.get(eff_qp.cutoff_quality, 4)
        recent_48h_cutoff = now_utc - timedelta(hours=48)
        pref_accs = [
            str(x or "").strip()
            for x in (extra.get("preferred_accounts") if isinstance(extra.get("preferred_accounts"), list) else [])
            if str(x or "").strip()
        ]
        detailed = collect_library_existing_episodes_detailed(
            db, account_name=getattr(task, "account_name", None), account_names=pref_accs or None,
            taskname=str(getattr(task, "taskname", "") or ""), tmdb_series_title=tmdb_series_title,
            tmdb_id=tid_q or None, media_type=mt_q or None,
            task_uid=getattr(task, "task_uid", None), savepath=getattr(task, "savepath", None),
        )
        for ep_key, metas in detailed.items():
            if not metas:
                continue
            best_meta = max(metas, key=lambda m: (int(m.resolution_rank), int(m.size or 0)))
            if int(best_meta.resolution_rank) >= cutoff_rank:
                continue
            ing_dt = best_meta.ingested_at
            if ing_dt is None:
                continue
            if ing_dt.tzinfo is None:
                ing_dt = ing_dt.replace(tzinfo=timezone.utc)
            if ing_dt >= recent_48h_cutoff:
                return (
                    True,
                    f"under_cutoff_48h:{ep_key}:{best_meta.quality_label}<{eff_qp.cutoff_quality}",
                    unavailable_hint,
                )

    return False, "quality_satisfied", unavailable_hint


def _is_drama_task_caught_up_with_tmdb(
    db: Session,
    task: Any,
    *,
    video_rows: list[tuple[int, str, str]] | None = None,
    acc_id_by_name: dict[str, int] | None = None,
) -> tuple[bool, str]:
    """只用快照和媒体库证明确已追平。"""
    from app.models.task_savepath_snapshot import TaskSavepathSnapshot
    from app.services.drama_update_progress import (
        apply_library_fallback,
        unresolved_library_gaps,
        build_drama_update_progress,
    )
    from app.services.tmdb_cache import get_tmdb_detail_cached

    extra = _task_extra(task)
    media_type = str(getattr(task, "tmdb_media_type", "") or extra.get("media_type") or "").strip().lower()
    try:
        tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    except (TypeError, ValueError):
        tmdb_id = 0
    task_uid = str(getattr(task, "task_uid", "") or "").strip()

    if media_type == "movie":
        lib_prog = search_batch.library_progress(db, task, extra, None, video_rows, acc_id_by_name)
        if int(lib_prog.get("saved_files_count") or 0) >= 1:
            return True, "movie_already_saved"
        raw_hist = getattr(task, "transferred_history_json", None)
        if raw_hist:
            try:
                hist = json.loads(str(raw_hist))
                if isinstance(hist, (list, dict)) and len(hist) >= 1:
                    return True, "movie_already_transferred"
            except Exception as exc:
                logger.debug("parse transferred_history_json failed: %s", exc)
        return False, "movie_not_saved"

    if tmdb_id <= 0 or media_type != "tv":
        return False, "no_tmdb_tv"

    try:
        configured, detail_obj, _uw, _ew, _row = get_tmdb_detail_cached(db, media_type="tv", tmdb_id=tmdb_id)
    except Exception as exc:
        logger.debug("when_outdated load tmdb detail failed task_id=%s err=%s", getattr(task, "id", None), exc)
        return False, "tmdb_unavailable"
    if not configured or not isinstance(detail_obj, dict):
        return False, "tmdb_missing"

    snapshot = None
    if task_uid:
        snapshot = db.scalar(select(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid == task_uid)
                             .order_by(TaskSavepathSnapshot.captured_at.desc(), TaskSavepathSnapshot.id.desc()))
        if snapshot and snapshot.savepath.rstrip("/") != str(task.savepath or "").rstrip("/"):
            snapshot = None
    progress = build_drama_update_progress(tmdb_details=detail_obj, snapshot=snapshot)
    lib_prog = search_batch.library_progress(db, task, extra, detail_obj, video_rows, acc_id_by_name)
    progress = apply_library_fallback(
        progress, library=lib_prog, library_episode_numbers=lib_prog.get("saved_episode_numbers"),
        library_season_episodes=lib_prog.get("saved_season_episodes"),
    )
    target, total = policy.season_target(task, detail_obj)
    if target and total and not lib_prog.get("completion_blocked"):
        saved = policy.landed_episodes(lib_prog, target)
        if len(saved) >= total and all(ep in saved for ep in range(1, total + 1)):
            return True, f"caught_up_S{target:02d}E{total:02d}"
    if ephemeral.is_linkless_autosource(task, extra) and ephemeral.caught_up(lib_prog, target):
        evidence = lib_prog["progress_evidence"]
        return True, f"caught_up_S{evidence['saved_season']:02d}E{evidence['saved_episode']:02d}"
    if unresolved_library_gaps(lib_prog, progress) or (target and progress.saved_season != target):
        return False, "missing_episodes"
    if progress.available and progress.is_latest is True and not progress.missing_episodes:
        return True, f"caught_up_S{int(progress.saved_season if progress.saved_season is not None else 1):02d}E{int(progress.saved_episode or 0):02d}"
    return False, str(progress.reason or "behind_or_unknown")


def _record_caught_up_probe_timestamp(task: Any, *, now_utc: datetime, db: Session | None = None) -> None:
    stamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    merge_task_extra_fields(task, lambda extra: extra.__setitem__("last_caught_up_probe_at", stamp), db=db)


def _evaluate_when_outdated_gate(
    db: Session,
    task: Any,
    *,
    video_rows: list[tuple[int, str, str]] | None = None,
    acc_id_by_name: dict[str, int] | None = None,
    now_utc: datetime | None = None,
) -> tuple[bool, str, bool]:
    """已完结时硬跳过，连载中按慢速周期复查。"""
    from app.services.tmdb_cache import get_tmdb_detail_cached

    caught_up, caught_reason = _is_drama_task_caught_up_with_tmdb(
        db, task, video_rows=video_rows, acc_id_by_name=acc_id_by_name,
    )
    if not caught_up:
        return False, caught_reason, False

    if caught_reason in {"movie_already_saved", "movie_already_transferred"}:
        return True, caught_reason, False

    extra = _task_extra(task)
    auto_search = get_auto_search_config(task)
    try:
        tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    except (TypeError, ValueError):
        tmdb_id = 0

    if tmdb_id > 0:
        try:
            configured, detail_obj, _uw, _ew, _row = get_tmdb_detail_cached(db, media_type="tv", tmdb_id=tmdb_id)
        except Exception as exc:
            logger.debug("when_outdated gate load tmdb detail skipped task_id=%s err=%s", getattr(task, "id", None), exc)
            configured, detail_obj = False, None
        if configured and isinstance(detail_obj, dict):
            tmdb_status = str(detail_obj.get("status") or "").strip().lower()
            is_ended = (tmdb_status in {"ended", "canceled"}) or bool(extra.get("ended"))
            has_next = isinstance(detail_obj.get("next_episode_to_air"), dict)
            target, total_eps = policy.season_target(task, detail_obj)
            if is_ended and not has_next:
                # caught_up proves every aired slot from the union of snapshot and library.
                match = re.search(r"S(\d+)E(\d+)$", caught_reason)
                if (not total_eps and target is None) or (
                        total_eps and match and target in (None, int(match[1])) and int(match[2]) >= total_eps):
                    return True, caught_reason, False
                lib_prog = search_batch.library_progress(db, task, extra, detail_obj, video_rows, acc_id_by_name)
                if (target is None and int(lib_prog.get("saved_episodes") or 0) >= total_eps and not lib_prog.get("missing_episodes")
                        and not lib_prog.get("missing_season_episodes")):
                    return True, caught_reason, False

    eff_now = now_utc or datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    try:
        probe_hours = max(1, min(72, int(auto_search.get("tmdb_lag_probe_hours") or 12)))
    except (TypeError, ValueError):
        probe_hours = 12
    last_probe_raw = str(extra.get("last_caught_up_probe_at") or "").strip()
    if last_probe_raw:
        try:
            last_probe_dt = datetime.fromisoformat(last_probe_raw.replace("Z", "+00:00"))
            if last_probe_dt.tzinfo is None:
                last_probe_dt = last_probe_dt.replace(tzinfo=timezone.utc)
            if (eff_now - last_probe_dt) < timedelta(hours=probe_hours):
                return True, f"{caught_reason}_cooldown", False
        except ValueError:
            logger.debug("parse last_caught_up_probe_at skipped: %s", last_probe_raw)
    return False, f"{caught_reason}_soft_probe", True


def _record_auto_search_timestamp(task: Any, *, now_utc: datetime, db: Session | None = None) -> None:
    stamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _upd(extra: dict[str, Any]) -> None:
        auto_cfg = dict(extra.get("auto_search") or {}) if isinstance(extra.get("auto_search"), dict) else {}
        auto_cfg["last_auto_search_at"] = stamp
        extra["auto_search"] = auto_cfg

    merge_task_extra_fields(task, _upd, db=db)


def run_auto_search_drama_tasks(db: Session | None = None, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """按任务巡检策略和冷却时间搜源。失效链接允许立即补救，手动主链仍须遵守外搜开关。"""
    from app.services.system_settings import get_drama_quality_policy

    caller = db
    eff_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    with search_batch.read_session(caller) as reader:
        global_quality_policy = get_drama_quality_policy(reader)

    if caller is None:
        from app.services.dl302_strm_parts.targeted import recover_catchups
        recover_catchups()
    checked = failed = skipped_cooldown = skipped_caught_up = quality_rechecked = 0
    updated_task_ids: list[int] = []

    for db, task in search_batch.candidates(caller, ephemeral.schedule_config):
        if ephemeral.is_linkless_autosource(task):
            res = ephemeral.scheduled(db, task, eff_now, caller is None)
            if res.get("checked"):
                checked += 1
                failed += int(res.get("failed", False))
                quality_rechecked += int(res.get("quality_recheck", False))
                if res.get("queued"):
                    updated_task_ids.append(task.id)
            elif res["reason"] == "cooldown":
                skipped_cooldown += 1
            else:
                skipped_caught_up += 1
            continue
        cfg = get_auto_search_config(task)
        trigger = str(cfg.get("trigger") or "both").strip().lower()
        has_url = bool(str(getattr(task, "shareurl", "") or "").strip())
        is_banned = bool(getattr(task, "shareurl_ban", False))
        has_healthy_url = has_url and not is_banned

        if trigger == "on_missing" and has_healthy_url:
            continue

        needs_quality_recheck = False
        q_recheck_reason = ""
        unavailable_hint = False
        if has_healthy_url:
            needs_quality_recheck, q_recheck_reason, unavailable_hint = _task_needs_quality_recheck(
                db, task, global_policy=global_quality_policy, now_utc=eff_now,
            )
            override_interval: int | None = None
            if needs_quality_recheck:
                base_iv = _resolve_auto_search_interval_minutes(cfg)
                if unavailable_hint:
                    override_interval = max(base_iv, 720)
                else:
                    override_interval = min(base_iv, 150) if base_iv > 0 else 0
            in_cooldown, _rem = _is_in_auto_search_cooldown(
                cfg,
                now_utc=eff_now,
                override_interval_minutes=override_interval,
            )
            if in_cooldown:
                skipped_cooldown += 1
                continue

        is_soft_probe = False
        if trigger in {"when_outdated", "both"} and has_healthy_url:
            if needs_quality_recheck:
                caught_up, _reason = _is_drama_task_caught_up_with_tmdb(db, task)
                if caught_up:
                    quality_rechecked += 1
                    logger.info(
                        "[shareurl_autoupdate] 集数已追平 TMDB 但触发高画质复查 task_id=%s reason=%s hint=%s",
                        getattr(task, "id", None),
                        q_recheck_reason,
                        unavailable_hint,
                    )
            else:
                should_skip_caught, _gate_reason, is_soft_probe = _evaluate_when_outdated_gate(db, task, now_utc=eff_now)
                if should_skip_caught:
                    skipped_caught_up += 1
                    continue

        checked += 1
        task_id = task.id
        if caller is None and db.in_transaction():
            db.commit()
        try:
            res = resolve_drama_shareurl_update(
                db, task, respect_toggle=True, trigger="scheduled_batch", quality_recheck=needs_quality_recheck,
            )
        except Exception as exc:
            failed += 1
            logger.warning("追剧任务自动搜源失败 task_id=%s err=%s", task_id, exc)
            res = {}
            if caller is None:
                db.close()
                task = search_batch.reload_task(db, task_id)
                if task is None:
                    continue
        _record_auto_search_timestamp(task, now_utc=eff_now)
        if is_soft_probe:
            _record_caught_up_probe_timestamp(task, now_utc=eff_now)
        if res.get("updated") or res.get("queued"):
            updated_task_ids.append(task_id)
            policy.transfer_after_commit(db, [task_id])
        if caller is None:
            db.commit()
    return {
        "checked": checked,
        "updated": len(updated_task_ids), "updated_task_ids": updated_task_ids,
        "failed": failed,
        "skipped_cooldown": skipped_cooldown,
        "skipped_caught_up": skipped_caught_up,
        "quality_rechecked": quality_rechecked,
    }


import threading as _auto_search_threading

_ACTIVE_AUTO_SEARCH_LOCK = _auto_search_threading.Lock()
_ACTIVE_AUTO_SEARCH_TASKS: set[int] = set()


def _get_active_auto_search_lock():
    return _ACTIVE_AUTO_SEARCH_LOCK


def downgrade_summary(reason: Any = None) -> str:
    text = scrub_sensitive_text(reason) if isinstance(reason, str) else ""
    text = " ".join(text.split()).rstrip("，。 ").removesuffix("已保留原链接").rstrip("，。 ")
    if len(text) > 80:
        text = text[:79].rstrip() + "…"
    return f"{text or '找到的资源画质或完整度较低'}，已保留原链接"


def _search_summary(action: str, reason: str, downgrade_reason: Any = None) -> str:
    prefix = "首次自动搜源" if action == "initial_backfill" else "手动搜源"
    outcome = {
        "verified_source": "已确认可用资源，准备转存",
        "updated": "已找到可用的分享链接并设为当前链接",
        "failed": "未成功，请稍后再试",
        "search_budget_exceeded": "用时较长，稍后会按计划继续查找",
        "preview_incomplete": "未能完整预览分享目录，已保留原链接",
        "fetch_timeout": "等待时间过长，稍后会按计划继续查找",
        "circuit_open": "暂时无法连接到资源站，稍后会按计划重试",
        "skip_downgrade": downgrade_summary(downgrade_reason),
        "queued_episode": "已将单集加入补存队列，保留合集主链",
        "cross_drive_backup": "已找到其他网盘的备用链接，原链接失效且新视频保存成功后才切换",
        "skip_content_mismatch": "找到的内容与剧集不符，已跳过",
        "same_shareurl": "找到的链接与当前链接相同",
        "magnet_offline_submitted": "未找到分享链接，已改用磁力下载",
    }.get(reason, "暂未找到可用资源，后续将按计划继续追更")
    return prefix + outcome


def _record_search_result(db: Session, task: Any, action: str, trigger: str, res: dict[str, Any]) -> None:
    from app.services import operation_logs

    updated = bool(res.get("updated"))
    progressed = bool(res.get("updated") or res.get("queued"))
    reason = "updated" if updated else str(res.get("reason") or "no_result")
    status = "success" if progressed else ("failed" if reason == "failed" else "skipped")
    def _upd_result(extra: dict[str, Any]) -> None:
        cfg = dict(extra.get("auto_search") or {}) if isinstance(extra.get("auto_search"), dict) else {}
        cfg.update(pending_initial_search=False, last_search_reason=reason, last_search_status=status)
        extra["auto_search"] = cfg

    merge_task_extra_fields(task, _upd_result, db=db)
    summary = _search_summary(action, reason, (res.get("diff") or {}).get("reason"))
    detail = dict(res.get("candidate_log") or {})
    detail.update(reason=reason, updated=updated, queued=bool(res.get("queued")), checked=bool(res.get("checked")))
    if updated:
        detail.update({key: res[key] for key in ("season", "episode") if key in res})
    progress = detail.get("progress")
    if not isinstance(progress, dict):
        progress = {"stage": reason, "done": 1, "total": 1}
    detail["progress"] = {**progress, "message": summary}
    operation_logs.write_operation_log(
        db, module="drama_auto_search", action=action, status=status, trigger=trigger,
        target_type="task", target_id=str(task.id), target_name=task.taskname,
        summary=summary, detail=repair_gates.redact_detail_shareurls(detail),
    )


def _run_auto_search(tid: int, *, action: str, trigger: str, name: str) -> None:
    from app.db.session import SessionLocal
    from app.models.task import Task
    from app.services import task_heartbeat
    from app.services.tasks import trigger_async_initial_run_for_task

    initial = action == "initial_backfill"
    with task_heartbeat.start_task(
        f"drama_auto_search:{action}:{tid}", kind="drama_auto_search", module="drama_auto_search",
        action=action, name=name, stage="prepare", progress="正在准备搜源", timeout_seconds=180.0,
    ) as hb, SessionLocal() as db:
        task = db.get(Task, tid)
        if task is None or (initial and not task.enabled):
            return
        try:
            res = resolve_drama_shareurl_update(
                db, task, respect_toggle=False, trigger=trigger, log_update=False,
                on_progress=lambda stage, progress=None, done=None, total=None: hb.beat(
                    stage, progress=progress, done=done, total=total
                ),
            )
            _record_search_result(db, task, action, trigger, res)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("后台自动搜源失败 task_id=%s action=%s", tid, action)
            task = db.get(Task, tid)
            if task is not None:
                _record_search_result(db, task, action, trigger, {"reason": "failed"})
                db.commit()
            return
        if action not in {"initial_backfill", "manual_search"} or not (res.get("updated") or res.get("queued")):
            return
        db.refresh(task, attribute_names=["enabled", "taskname"])
        if not task.enabled:
            return
        task_name = task.taskname

    trigger_async_initial_run_for_task(tid, task_name=task_name, **({"plan": res["plan"]} if "plan" in res else {}))


def trigger_async_auto_search_for_task(
    task_id: int,
    *,
    action: str = "initial_backfill",
    trigger: str = "auto",
    task_name: str | None = None,
) -> dict[str, Any]:
    """F-073 / R2-80 / R2-81: 在后台线程异步搜源并回填主链接（短事务 + 防重入 + 分阶段心跳可见）。"""
    from app.services.tasks import skip_drama_background_jobs

    tid = int(task_id)
    lock = _get_active_auto_search_lock()
    with lock:
        if tid in _ACTIVE_AUTO_SEARCH_TASKS:
            return {
                "ok": True,
                "queued": False,
                "already_running": True,
                "task_id": tid,
                "checked": False,
                "updated": False,
                "message": "该任务已在后台搜源中，请在运行日志「进行中」查看实时进度",
            }
        if skip_drama_background_jobs():
            return {
                "ok": True,
                "queued": True,
                "already_running": False,
                "task_id": tid,
                "checked": False,
                "updated": False,
                "message": "已提交后台搜源，请在运行日志「进行中」查看实时进度",
            }
        _ACTIVE_AUTO_SEARCH_TASKS.add(tid)

    label_title = str(task_name or "").strip() or f"任务 #{tid}"
    hb_name = f"自动搜源（{label_title}）" if action != "initial_backfill" else f"首次自动搜源（{label_title}）"

    def _worker(_ctx: Any) -> None:
        try:
            _run_auto_search(tid, action=action, trigger=trigger, name=hb_name)
        finally:
            with lock:
                _ACTIVE_AUTO_SEARCH_TASKS.discard(tid)

    from app.services.background_jobs import background_job_manager

    try:
        background_job_manager.submit(
            "drama_auto_search", _worker, name=hb_name, dedup_key=f"task:{tid}", max_concurrency=2,
        )
    except Exception:
        with lock:
            _ACTIVE_AUTO_SEARCH_TASKS.discard(tid)
        logger.exception("未能安排追剧搜源 task_id=%s", tid)
        if action != "initial_backfill":
            raise
        return {"ok": False, "queued": False, "task_id": tid, "message": "未能安排搜源，将按计划继续追更"}
    return {"ok": True, "queued": True, "already_running": False, "task_id": tid, "checked": False, "updated": False, "message": "已提交后台搜源，请在运行日志「进行中」查看实时进度"}


# v2.66.0: 统一追剧换链与失效链修复入口（保留 drama_share_repair 模块路径向后兼容）
from app.services.drama_share_repair import repair_banned_drama_tasks  # noqa: E402,F401
