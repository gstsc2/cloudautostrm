"""v3.5.0 Phase 5-2 工单 A: 追剧自动换链三道门（归因/最小进度契约/分层预算调度/身份证明/4阶段状态/回执对账/版本锁/白盒5态）。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json

from app.services import drama_variety as variety
import logging
import re
import time
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.task import Task
from app.services.drama_content_guard import (
    ContentCheckResult, estimate_expected_aired_episodes, matches_work_name,
    preview_episode_files, preview_max_episode, work_year, evaluate_share_content_mismatch, extract_explicit_seasons_from_texts,
)
from app.services.drama_quality_policy import detect_resolution_rank
from app.services.drama_share_expiry import classify_share_failure, redact_share_url_for_log
from app.services.drama_source_reputation import (
    availability_tiebreak_score,
    extract_channel_key,
    partition_candidates_by_reputation,
)
from app.services.invalid_share_links import canonical_share_key, share_key
from app.services.resource_share_identity import (
    confirmed_special_episodes, is_foreign_explicit_season_candidate, normalize_share_identity,
)
from app.services.share_identify import (
    ShareWorkEvidence, _foreign_episode_title, _learn_confirmed_share_alias, _name, _package_year_conflict, _path,
    mixed_files, package_years, preview_files, resolve_target,
)
from app.services.task_savepath_snapshot import is_main_episode_name
from app.services.title_match import extract_progress, parse_title

logger = logging.getLogger(__name__)

# 白盒 5 态结果常量
OUTCOME_SEARCH_FAILED = "search_failed"
OUTCOME_CONFIRMED_INVALID = "found_but_confirmed_invalid"
OUTCOME_UNVERIFIED_OR_BUDGET = "candidates_unverified_or_budget_exhausted"
OUTCOME_IDENTITY_MISMATCH = "identity_mismatch"
OUTCOME_REPLACEABLE_FOUND = "replaceable_found"

VALID_OUTCOME_STATES = frozenset({
    OUTCOME_SEARCH_FAILED,
    OUTCOME_CONFIRMED_INVALID,
    OUTCOME_UNVERIFIED_OR_BUDGET,
    OUTCOME_IDENTITY_MISMATCH,
    OUTCOME_REPLACEABLE_FOUND,
})

REPAIR_STAGES = ("candidate_found", "resource_ready", "binding_switched", "library_verified")

_RE_RANGE_DATE_PERIOD = re.compile(
    r"(?:更新至|更至|连载至|已更新?至|第)?\s*((?:19|20)?\d{2}[.\-/]?\d{2}(?:[.\-/]\d{2})?)\s*期",
    re.IGNORECASE,
)
_RE_RANGE_GENERIC_HINT = re.compile(
    r"(?:更新至|更至|连载至|已更新?至)\s*(?:最新|第?\s*\d{1,4}\s*[集期话話]?)",
    re.IGNORECASE,
)
_RE_EXPLICIT_4DIGIT_EP = re.compile(
    r"(?:\bS\d{1,2}\s*E0*(\d{4})\b|\bEP(?:ISODE)?\s*0*(\d{4})\b|第\s*0*(\d{4})\s*[集话話])",
    re.IGNORECASE,
)
_RE_PART_UPPER = re.compile(r"(?:[\(（\[【\s]|^)上(?:期|集|篇)?(?:[\)）\]】\s._\-]|$)")
_RE_PART_MIDDLE = re.compile(r"(?:[\(（\[【\s]|^)中(?:期|集|篇)?(?:[\)）\]】\s._\-]|$)")
_RE_PART_LOWER = re.compile(r"(?:[\(（\[【\s]|^)下(?:期|集|篇)?(?:[\)）\]】\s._\-]|$)")
_RE_PART_CN_INLINE = re.compile(r"(第\s*\d+\s*期|\d{4,8})\s*(上|中|下)(?!\w)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_extra_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError) as exc:
        logger.debug("parse task extra_json skipped: %s", type(exc).__name__)
        return {}


def manual_search_locked(task: Any) -> bool:
    """An explicit manual opt-out overrides legacy 115 and emergency repair flags."""
    if not str(getattr(task, "shareurl", "") or "").strip():
        return False
    extra = _parse_extra_json(getattr(task, "extra_json", None))
    cfg = extra.get("auto_search")
    return cfg is False or (isinstance(cfg, dict) and (
        ("enabled" in cfg and cfg["enabled"] is not True)
        or (cfg.get("keep_manual") and not cfg.get("enabled"))
    ))


def _is_valid_mmdd_digits(digits: str) -> bool:
    if len(digits) == 4 and digits.isdigit():
        mm, dd = int(digits[:2]), int(digits[2:])
        return 1 <= mm <= 12 and 1 <= dd <= 31
    if len(digits) == 8 and digits.isdigit() and digits.startswith(("19", "20")):
        mm, dd = int(digits[4:6]), int(digits[6:8])
        return 1 <= mm <= 12 and 1 <= dd <= 31
    return False


@dataclass(slots=True, frozen=True)
class ProgressMarkerContract:
    """门② 最小进度契约：物理分离「原始标记 / 解释类型 / 是否够证据落槽」。"""

    raw_marker: str
    interpretation_kind: str  # explicit_slot | range_hint | unknown
    slot_evidence_sufficient: bool
    season: int | None = None
    episode: int | None = None
    hint_text: str = ""


def parse_progress_marker_contract(
    title: str | None,
    *,
    tv_seasons: list[dict[str, Any]] | None = None,
) -> ProgressMarkerContract:
    """区分日期线索与明确的季集编号，保留长篇四位集号。"""
    text = str(title or "").strip()
    if not text:
        return ProgressMarkerContract("", "unknown", False, None, None, "")

    parsed = parse_title(text)
    season = parsed.season
    episode = parsed.episode

    # 1. 日期型期号范围线索（如 更新至1217期 / 第1217期 / 更新至20251217期 / 更新至12.17期）
    m_date_p = _RE_RANGE_DATE_PERIOD.search(text)
    if m_date_p:
        raw_digits = re.sub(r"[^0-9]", "", m_date_p.group(1) or "")
        if _is_valid_mmdd_digits(raw_digits):
            marker = m_date_p.group(0).strip()
            return ProgressMarkerContract(
                raw_marker=marker,
                interpretation_kind="range_hint",
                slot_evidence_sufficient=False,
                season=season,
                episode=None,
                hint_text=marker,
            )

    # 2. 明确 4 位长篇集号（如 柯南 第1150集 / S01E1150 / EP1120），严禁一刀切拒绝
    m_ep4 = _RE_EXPLICIT_4DIGIT_EP.search(text)
    if m_ep4:
        ep_val = int(next(g for g in m_ep4.groups() if g))
        return ProgressMarkerContract(
            raw_marker=m_ep4.group(0).strip(),
            interpretation_kind="explicit_slot",
            slot_evidence_sufficient=True,
            season=season if season is not None else 1,
            episode=ep_val,
            hint_text=m_ep4.group(0).strip(),
        )

    # 3. 一般范围更新提示（如 更新至第12集 / 更新至最新 / 更至08期）
    m_range = _RE_RANGE_GENERIC_HINT.search(text)
    if m_range:
        marker = m_range.group(0).strip()
        if episode is None:
            return ProgressMarkerContract(
                raw_marker=marker,
                interpretation_kind="range_hint",
                slot_evidence_sufficient=False,
                season=season,
                episode=None,
                hint_text=marker,
            )
        # 帖子宣传的“更新至N集”可用于优先排序，但仍须预览证实目录内确有该集文件才能落槽
        return ProgressMarkerContract(
            raw_marker=marker,
            interpretation_kind="range_hint",
            slot_evidence_sufficient=False,
            season=season,
            episode=episode,
            hint_text=marker,
        )

    if episode is not None:
        sn = season if season is not None else 1
        return ProgressMarkerContract(
            raw_marker=f"S{sn:02d}E{episode:02d}",
            interpretation_kind="explicit_slot",
            slot_evidence_sufficient=True,
            season=sn,
            episode=episode,
            hint_text=f"S{sn:02d}E{episode:02d}",
        )

    return ProgressMarkerContract("", "unknown", False, season, None, "")


def dedupe_candidates_preserving_attribution(
    suggestions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """门② 同分享多条转发合并预览但保留来源归因，严禁误合并不同分享子目录或不同提取码。"""
    deduped: list[dict[str, Any]] = []
    merged_records: list[dict[str, Any]] = []
    # (drive_type, share_code, subdir_fid) -> list of (pwd, item_copy)
    buckets: dict[tuple[str, str, str], list[tuple[str, dict[str, Any]]]] = {}
    fallback_seen: dict[str, dict[str, Any]] = {}

    for raw in suggestions or ():
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("shareurl") or "").strip()
        if not url:
            continue
        attr = {
            "source": str(raw.get("source_key") or raw.get("source") or "").strip(),
            "channel": str(raw.get("channel") or raw.get("channel_name") or "").strip(),
            "channel_key": extract_channel_key(raw),
            "url_redacted": redact_share_url_for_log(url),
        }
        ident = normalize_share_identity(url)
        if ident is None:
            if url in fallback_seen:
                fallback_seen[url].setdefault("merged_attributions", []).append(attr)
                merged_records.append({
                    "url_redacted": attr["url_redacted"],
                    "channel_key": attr["channel_key"],
                    "disposition": "merged_duplicate",
                    "reason": "与已保留候选指向同一分享链接",
                })
                continue
            copy = dict(raw)
            copy["merged_attributions"] = [attr]
            fallback_seen[url] = copy
            deduped.append(copy)
            continue

        dt, code, subdir_fid, pwd = ident
        base_key = (dt, code, subdir_fid)
        entries = buckets.setdefault(base_key, [])
        matched_idx: int | None = None
        for idx, (ex_pwd, _ex_item) in enumerate(entries):
            if ex_pwd and pwd and ex_pwd != pwd:
                continue
            matched_idx = idx
            break
        if matched_idx is None:
            copy = dict(raw)
            copy["canonical_share_key"] = f"{dt}:{code}:{subdir_fid}" if subdir_fid else f"{dt}:{code}"
            copy["merged_attributions"] = [attr]
            entries.append((pwd, copy))
            deduped.append(copy)
        else:
            ex_pwd, ex_item = entries[matched_idx]
            ex_item.setdefault("merged_attributions", []).append(attr)
            # 若新转发带有提取码而旧项缺失，升级 URL 同时保留来源归因
            if pwd and not ex_pwd:
                ex_item["shareurl"] = url
                entries[matched_idx] = (pwd, ex_item)
            if len(str(raw.get("taskname") or "")) > len(str(ex_item.get("taskname") or "")):
                ex_item["taskname"] = raw.get("taskname")
            merged_records.append({
                "url_redacted": attr["url_redacted"],
                "channel_key": attr["channel_key"],
                "disposition": "merged_duplicate",
                "reason": "同分享多条转发已合并预览并保留来源归因",
            })

    return deduped, merged_records


@dataclass(slots=True, frozen=True)
class PreviewScheduleBudget:
    total_budget: int = 10
    explicit_quota: int = 6
    unknown_quota: int = 3
    reprobe_quota: int = 1
    max_per_channel: int = 2


@dataclass(slots=True)
class PreviewSchedulePlan:
    selected: list[dict[str, Any]] = field(default_factory=list)
    selected_buckets: dict[str, str] = field(default_factory=dict)  # shareurl -> explicit|unknown|reprobe
    reprobe_channels: list[str] = field(default_factory=list)
    pre_dispositions: list[dict[str, Any]] = field(default_factory=list)
    has_unpreviewed_candidates: bool = False
    unpreviewed_count: int = 0
    cooldown_skipped_count: int = 0
    rate_limited_skipped_count: int = 0
    budget_used: int = 0
    budget_total: int = 0


def _channel_round_robin_pick(
    pool: list[dict[str, Any]],
    *,
    limit: int,
    max_per_channel: int,
    channel_counts: dict[str, int],
    already_selected: set[str],
) -> list[dict[str, Any]]:
    """按频道轮询挑出候选，限制单频道占位避免刷屏挤占预算。"""
    if limit <= 0 or not pool:
        return []
    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for item in pool:
        url = str(item.get("shareurl") or "").strip()
        if not url or url in already_selected:
            continue
        ck = extract_channel_key(item) or "__anon__"
        if ck not in grouped:
            grouped[ck] = []
            order.append(ck)
        grouped[ck].append(item)

    picked: list[dict[str, Any]] = []
    progressed = True
    while len(picked) < limit and progressed:
        progressed = False
        for ck in order:
            if len(picked) >= limit:
                break
            used = channel_counts.get(ck, 0)
            if max_per_channel > 0 and used >= max_per_channel:
                continue
            bucket = grouped[ck]
            while bucket:
                cand = bucket.pop(0)
                u = str(cand.get("shareurl") or "").strip()
                if not u or u in already_selected:
                    continue
                already_selected.add(u)
                channel_counts[ck] = used + 1
                picked.append(cand)
                progressed = True
                break
    return picked


def _filter_live_schedule_candidates(
    deduped: list[dict[str, Any]],
    *,
    dead: set[str],
    limited_drives: set[str],
    explicit_target_season: int | None,
    max_tmdb_season: int | None,
    plan: PreviewSchedulePlan,
) -> list[dict[str, Any]]:
    live: list[dict[str, Any]] = []
    for item in deduped:
        url = str(item.get("shareurl") or "").strip()
        title = str(item.get("taskname") or item.get("content") or "").strip()
        ck = extract_channel_key(item)
        url_red = redact_share_url_for_log(url)
        dt = str(item.get("drive_type") or AdapterRegistry.detect_drive_type(url) or "").strip().lower()
        if dt and dt in limited_drives:
            plan.rate_limited_skipped_count += 1
            plan.pre_dispositions.append({
                "url_redacted": url_red, "channel_key": ck,
                "disposition": "unverified_rate_limited", "reason": f"网盘 {dt} 处于限流冷却中，按规则等待",
            })
            continue
        if url in dead:
            plan.pre_dispositions.append({
                "url_redacted": url_red, "channel_key": ck,
                "disposition": "confirmed_invalid", "reason": "单链负缓存确认失效（未续命 TTL）",
            })
            continue
        if is_foreign_explicit_season_candidate([title], explicit_target_season, max_tmdb_season=max_tmdb_season):
            plan.pre_dispositions.append({
                "url_redacted": url_red, "channel_key": ck,
                "disposition": "identity_mismatch", "reason": "目标为特别篇（S00），标题含其他季" if explicit_target_season == 0 else "标题显式标注为其他季",
            })
            continue
        live.append(item)
    return live


def _partition_explicit_and_unknown(
    normal_items: list[dict[str, Any]],
    *,
    channels_map: dict[str, dict[str, Any]],
    current_key: tuple[int, int] | None,
    missing_se: set[tuple[int, int]] | None,
    tv_seasons: list[dict[str, Any]] | None,
    allow_same_episode_higher_quality: bool,
    recover_equivalent: bool,
    emergency_repair: bool,
    current_resolution_rank: int,
    explicit_target_season: int | None,
    plan: PreviewSchedulePlan,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    explicit_pool: list[tuple[tuple[int, ...], dict[str, Any]]] = []
    unknown_pool: list[tuple[tuple[int, ...], dict[str, Any]]] = []
    for idx, item in enumerate(normal_items):
        title = str(item.get("taskname") or item.get("content") or "").strip()
        contract = parse_progress_marker_contract(title, tv_seasons=tv_seasons)
        item["_progress_contract"] = contract
        ck = extract_channel_key(item)
        avail_tie = availability_tiebreak_score(channels_map.get(ck))
        res_rank = detect_resolution_rank(title)[0]
        dt_str = str(item.get("datetime") or "")
        sn = contract.season if contract.season is not None else (explicit_target_season if explicit_target_season is not None else 1)
        ep = contract.episode
        if ep is not None:
            cand_key = (int(sn), int(ep))
            fills_missing = bool(missing_se and any(ms == cand_key[0] and me <= cand_key[1] for ms, me in missing_se))
            if not fills_missing and current_key is not None:
                if cand_key < current_key and not emergency_repair:
                    plan.pre_dispositions.append({
                        "url_redacted": redact_share_url_for_log(item.get("shareurl")),
                        "channel_key": ck, "disposition": "not_higher", "reason": "标题标注集数低于当前进度",
                    })
                    continue
                if cand_key == current_key and not (recover_equivalent or emergency_repair):
                    if not (allow_same_episode_higher_quality and res_rank > int(current_resolution_rank or 1)):
                        plan.pre_dispositions.append({
                            "url_redacted": redact_share_url_for_log(item.get("shareurl")),
                            "channel_key": ck, "disposition": "not_higher", "reason": "标题集数未超过当前进度",
                        })
                        continue
            sort_k = (int(fills_missing), int(contract.slot_evidence_sufficient), int(sn), int(ep), res_rank, avail_tie, -idx)
            explicit_pool.append((sort_k, item))
        else:
            has_hint = 1 if contract.interpretation_kind == "range_hint" else 0
            same_sn_hint = int(explicit_target_season is not None and contract.season == explicit_target_season)
            sort_k = (same_sn_hint, has_hint, res_rank, avail_tie, int(bool(dt_str)), -idx)
            unknown_pool.append((sort_k, item))
    explicit_pool.sort(key=lambda pair: pair[0], reverse=True)
    unknown_pool.sort(key=lambda pair: pair[0], reverse=True)
    return [pair[1] for pair in explicit_pool], [pair[1] for pair in unknown_pool]


def _allocate_bucket_quotas(
    ordered_explicit: list[dict[str, Any]],
    ordered_unknown: list[dict[str, Any]],
    reprobe_items: list[dict[str, Any]],
    *,
    eff_budget: PreviewScheduleBudget,
    total_cap: int,
    emergency_repair: bool,
    plan: PreviewSchedulePlan,
) -> set[str]:
    selected_urls: set[str] = set()
    channel_counts: dict[str, int] = {}

    r_reprobe = min(max(0, eff_budget.reprobe_quota), len(reprobe_items), total_cap)
    reprobe_picked = _channel_round_robin_pick(
        reprobe_items, limit=r_reprobe, max_per_channel=1,
        channel_counts=channel_counts, already_selected=selected_urls,
    )
    remaining_after_reprobe = max(0, total_cap - len(reprobe_picked))

    raw_unknown_q = max(0, eff_budget.unknown_quota)
    if emergency_repair and ordered_unknown and remaining_after_reprobe >= 1:
        raw_unknown_q = max(1, raw_unknown_q)
    r_unknown = min(raw_unknown_q, len(ordered_unknown), remaining_after_reprobe)
    if ordered_explicit and remaining_after_reprobe >= 2 and r_unknown >= remaining_after_reprobe:
        r_unknown = remaining_after_reprobe - 1
    r_explicit = min(max(0, eff_budget.explicit_quota), len(ordered_explicit), max(0, remaining_after_reprobe - r_unknown))

    explicit_picked = _channel_round_robin_pick(
        ordered_explicit, limit=r_explicit, max_per_channel=eff_budget.max_per_channel,
        channel_counts=channel_counts, already_selected=selected_urls,
    )
    unknown_picked = _channel_round_robin_pick(
        ordered_unknown, limit=r_unknown, max_per_channel=eff_budget.max_per_channel,
        channel_counts=channel_counts, already_selected=selected_urls,
    )

    leftover = total_cap - (len(explicit_picked) + len(unknown_picked) + len(reprobe_picked))
    for pool_ref, target_list, per_ch in (
        (ordered_explicit, explicit_picked, eff_budget.max_per_channel),
        (ordered_unknown, unknown_picked, eff_budget.max_per_channel),
        (reprobe_items, reprobe_picked, 1),
    ):
        if leftover <= 0:
            break
        extra = _channel_round_robin_pick(
            pool_ref, limit=leftover, max_per_channel=per_ch,
            channel_counts=channel_counts, already_selected=selected_urls,
        )
        target_list.extend(extra)
        leftover -= len(extra)

    for bucket_name, bucket_items in (("explicit", explicit_picked), ("unknown", unknown_picked), ("reprobe", reprobe_picked)):
        for item in bucket_items:
            u = str(item.get("shareurl") or "").strip()
            item["_schedule_bucket"] = bucket_name
            plan.selected.append(item)
            plan.selected_buckets[u] = bucket_name
            ck_url = canonical_share_key(u) or share_key(u)
            if ck_url:
                plan.selected_buckets[ck_url] = bucket_name
            if bucket_name == "reprobe":
                ck = extract_channel_key(item)
                if ck and ck not in plan.reprobe_channels:
                    plan.reprobe_channels.append(ck)
    plan.budget_used = len(plan.selected)
    return selected_urls


def schedule_preview_candidates(
    db: Session,
    suggestions: list[dict[str, Any]],
    *,
    dead_urls: set[str] | None = None,
    rate_limited_drives: set[str] | None = None,
    reputation_channels: dict[str, dict[str, Any]] | None = None,
    current_season: int | None = None,
    current_episode: int | None = None,
    missing_se: set[tuple[int, int]] | None = None,
    tv_seasons: list[dict[str, Any]] | None = None,
    allow_same_episode_higher_quality: bool = False,
    recover_equivalent: bool = False,
    emergency_repair: bool = False,
    current_resolution_rank: int = 1,
    explicit_target_season: int | None = None,
    max_tmdb_season: int | None = None,
    budget: PreviewScheduleBudget | None = None,
    now_ts: int | None = None,
) -> PreviewSchedulePlan:
    """门② 分层预算调度器：同链合并保归因、跳过死链/异季/限流、独立冷却复验、急救硬保未知项预算。"""
    now = int(now_ts if now_ts is not None else time.time())
    eff_budget = budget or PreviewScheduleBudget(
        total_budget=10,
        explicit_quota=6 if emergency_repair else 8,
        unknown_quota=3 if emergency_repair else 1,
        reprobe_quota=1,
        max_per_channel=2,
    )
    total_cap = max(1, int(eff_budget.total_budget))
    plan = PreviewSchedulePlan(budget_total=total_cap)

    deduped, merged_recs = dedupe_candidates_preserving_attribution(suggestions)
    plan.pre_dispositions.extend(merged_recs)
    live_candidates = _filter_live_schedule_candidates(
        deduped,
        dead=set(dead_urls or ()),
        limited_drives={str(d or "").strip().lower() for d in (rate_limited_drives or ()) if str(d or "").strip()},
        explicit_target_season=explicit_target_season,
        max_tmdb_season=max_tmdb_season,
        plan=plan,
    )
    if not live_candidates:
        return plan

    normal_items, reprobe_items, cooled_items, _rep_stats = partition_candidates_by_reputation(
        db, live_candidates, now_ts=now, reputation_channels=reputation_channels,
    )
    if not normal_items and not reprobe_items and cooled_items:
        reprobe_items, cooled_items = cooled_items[:3], cooled_items[3:]
    for item in cooled_items:
        plan.cooldown_skipped_count += 1
        plan.pre_dispositions.append({
            "url_redacted": redact_share_url_for_log(item.get("shareurl")),
            "channel_key": extract_channel_key(item),
            "disposition": "channel_cooldown",
            "reason": "频道内容信誉冷却中，暂不消耗预览预算",
        })

    current_key = (
        (int(current_season), int(current_episode))
        if current_season is not None and current_episode is not None
        else None
    )
    ordered_explicit, ordered_unknown = _partition_explicit_and_unknown(
        normal_items,
        channels_map=reputation_channels or {},
        current_key=current_key,
        missing_se=missing_se,
        tv_seasons=tv_seasons,
        allow_same_episode_higher_quality=allow_same_episode_higher_quality,
        recover_equivalent=recover_equivalent,
        emergency_repair=emergency_repair,
        current_resolution_rank=current_resolution_rank,
        explicit_target_season=explicit_target_season,
        plan=plan,
    )
    selected_urls = _allocate_bucket_quotas(
        ordered_explicit, ordered_unknown, reprobe_items,
        eff_budget=eff_budget, total_cap=total_cap, emergency_repair=emergency_repair, plan=plan,
    )
    for pool_items in (ordered_explicit, ordered_unknown, reprobe_items):
        for item in pool_items:
            u = str(item.get("shareurl") or "").strip()
            if u and u not in selected_urls:
                plan.unpreviewed_count += 1
                plan.has_unpreviewed_candidates = True
                plan.pre_dispositions.append({
                    "url_redacted": redact_share_url_for_log(u),
                    "channel_key": extract_channel_key(item),
                    "disposition": "unverified_budget_exhausted",
                    "reason": "本轮预览预算已用完，还有候选未预览",
                })
    return plan


@dataclass(slots=True, frozen=True)
class IdentityVerificationResult:
    """门③ 自动/手动换链最低身份证明结果。"""

    verified: bool
    reason_code: str
    reason_message: str
    same_work: bool
    same_season_or_period: bool
    target_file_exists: bool
    confirmed_parts: tuple[str, ...] = ()
    unconfirmed_parts: tuple[str, ...] = ()
    conflict: bool = False
    season_source: str = "unconfirmed"
    work_evidence: ShareWorkEvidence | None = None
    target_file: Any = field(default=None, repr=False, compare=False)
    failure_kind: str = ""

    @property
    def verified_work_by_pyramid(self):
        return self.verified and self.work_evidence is not None


def _detect_variety_parts(names: list[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    has_up = any(_RE_PART_UPPER.search(n) or any(m.group(2) == "上" for m in _RE_PART_CN_INLINE.finditer(n)) for n in names)
    has_mid = any(_RE_PART_MIDDLE.search(n) or any(m.group(2) == "中" for m in _RE_PART_CN_INLINE.finditer(n)) for n in names)
    has_low = any(_RE_PART_LOWER.search(n) or any(m.group(2) == "下" for m in _RE_PART_CN_INLINE.finditer(n)) for n in names)
    if not (has_up or has_mid or has_low):
        return (), ()
    confirmed: list[str] = []
    unconfirmed: list[str] = []
    if has_up:
        confirmed.append("上期")
    else:
        unconfirmed.append("上期")
    if has_mid:
        confirmed.append("中期")
    if has_low:
        confirmed.append("下期")
    elif has_up:
        unconfirmed.append("下期")
    return tuple(confirmed), tuple(unconfirmed)


_RE_TRAILER_OR_SAMPLE = re.compile(
    r"(?:预告|預告|花絮|先导片|先導片|样片|樣片|片花|特辑|\btrailer\b|\bteaser\b|\bsample\b|\bpv\b|\bcm\b)",
    re.IGNORECASE,
)
_RE_CN_PERIOD_OR_EP = re.compile(r"第\s*\d{1,4}\s*[期集话話]")


def _is_verified_main_video_name(name: str, *, media_type: str) -> bool:
    s = str(name or "").strip()
    if not s:
        return False
    if media_type == "movie":
        return not bool(_RE_TRAILER_OR_SAMPLE.search(s))
    if variety.role(s) == "derivative" or _RE_TRAILER_OR_SAMPLE.search(s):
        return False
    if variety.period_of(s):
        return variety.period_evidence(s) is not None
    return is_main_episode_name(s)


def _select_file(preview, main_files, media, season, episode, target_file, mapper):
    if mixed_files(preview):
        return None
    if media == "movie" or season == 0 or any(variety.period_of(n) for n in main_files):
        rows = [row for row in preview_files(preview) if _name(row) in main_files]
    else:
        rows = [row for sn, ep, row in preview_episode_files(preview, mapper)
                if ep == episode and (season is None or sn == season) and _name(row) in main_files]
    if target_file is not None:
        selected = resolve_target(preview, target_file)
        return selected if selected in rows else None
    if len(rows) == 1:
        return rows[0]
    # 同期上下分段可以独立确认，不能将其中一段的识别结果借给另一段。
    if rows and all(variety.part_of(_name(row)) for row in rows):
        return rows
    return None


def _task_work_year(task: Any) -> int | None:
    """只读取任务的作品信息，避免把操作时间、历史候选或链接中的数字当作年份。"""
    sources = [getattr(task, field, None) for field in ("title", "taskname", "savepath")]
    extra = _parse_extra_json(getattr(task, "extra_json", None))
    for meta in (extra, extra.get("tmdb"), extra.get("tmdb_detail"), extra.get("auto_search")):
        if not isinstance(meta, dict):
            continue
        sources.extend(meta.get(key) for key in (
            "target_year", "tmdb_year", "year", "release_year", "release_date", "first_air_date",
            "title", "taskname", "tmdb_title", "target_title", "keyword", "search_keywords",
        ))
    for source in sources:
        values = source if isinstance(source, list) else [source]
        years = package_years(str(v).replace("\\", "/") for v in values if isinstance(v, (str, int)))
        if len(years) == 1:
            return years.pop()
    return None


def _check_expected_season(
    expected_season, candidate_season, pkg_seasons, from_unknown_bucket, confirmed_parts, unconfirmed_parts,
) -> IdentityVerificationResult | None:
    exp_sn = int(expected_season)
    if candidate_season is not None and int(candidate_season) != exp_sn:
        return IdentityVerificationResult(
            False, "season_mismatch", f"目标为第{exp_sn}季，候选解析为第{candidate_season}季",
            True, False, True, confirmed_parts=confirmed_parts, unconfirmed_parts=unconfirmed_parts, conflict=True,
        )
    if pkg_seasons and exp_sn not in pkg_seasons:
        return IdentityVerificationResult(
            False, "season_mismatch", f"包内仅见第{sorted(pkg_seasons)}季，不匹配目标第{exp_sn}季",
            True, False, True, confirmed_parts=confirmed_parts, unconfirmed_parts=unconfirmed_parts, conflict=True,
        )
    # 未知来源（无明确季集标记）且目标是第2季及以上时，必须由网盘包内证实同季（禁仅凭帖子标题放行）
    if from_unknown_bucket and exp_sn >= 2 and exp_sn not in pkg_seasons:
        return IdentityVerificationResult(
            False, "insufficient_season_evidence", f"未知候选包内无法证实属于目标第{exp_sn}季，停留在候选列表",
            True, False, True, confirmed_parts=confirmed_parts, unconfirmed_parts=unconfirmed_parts,
        )
    return None


def verify_commit_identity(
    *,
    tmdb_names: list[str],
    suggestion_title: str,
    preview: Any,
    expected_season: int | None = None,
    candidate_season: int | None = None,
    candidate_episode: int | None = None,
    media_type: str = "tv",
    claimed_episode: int | None = None,
    expected_aired_episodes: int | None = None,
    from_unknown_bucket: bool = False,
    target_title: str = "",
    work_evidence: ShareWorkEvidence | None = None, target_tmdb_id: int | str | None = None,
    target_file: Any = None, target_year: int | None = None, mapper=None, tmdb_detail=None,
    require_year_for_dated_share: bool = False,
    actual_max_episode: int | None = None, actual_video_count: int | None = None,
) -> IdentityVerificationResult:
    """门③ 最低提交证明：预览成功≠可自动换链，须同时验明「同一作品 + 同一季期/集 + 目标文件确实存在」。"""
    from app.services.share_preview_outcome import is_preview_usable_for_binding
    if not is_preview_usable_for_binding(preview):
        return IdentityVerificationResult(
            False, "preview_incomplete", "预览未完成，无法核验内容身份", False, False, False,
        )

    season = expected_season if expected_season is not None else candidate_season
    sample_names = list(getattr(preview, "sample_names", None) or ())
    root_dirs = list(getattr(preview, "root_dir_names", None) or ())
    share_title = str(getattr(preview, "share_title", "") or "").strip()
    video_count = max(int(getattr(preview, "video_count", 0) or 0), actual_video_count or 0)
    all_file_names = list(dict.fromkeys(_name(row) for row in preview_files(preview) if _name(row)))
    if media_type != "movie" and expected_season == 0:
        specials = confirmed_special_episodes(preview)
        main_files = [n for n, ep in specials.items() if ep == candidate_episode]
        if not main_files or is_foreign_explicit_season_candidate([suggestion_title], 0):
            return IdentityVerificationResult(
                False, "season_unconfirmed", "无法确认目标文件仅属于特别篇（S00），未自动换链", False, False, False,
            )
    else:
        main_files = [n for n in all_file_names if _is_verified_main_video_name(n, media_type=media_type) and not variety.preview_excluded(preview, n)]
    target_file_exists = bool(video_count > 0 and main_files)
    if not target_file_exists:
        return IdentityVerificationResult(
            False, "target_file_missing", "分享内未确认到有效正片视频文件（可能为空包或仅预告）", False, False, False,
        )

    season_source = "file_explicit"
    periods = variety.preview_periods(preview) if media_type != "movie" else []
    if media_type != "movie" and not periods and any(variety.period_of(n) for n in (target_title, suggestion_title)):
        return IdentityVerificationResult(False, "target_file_missing", "未确认目标期号或分段", False, False, False)
    if media_type != "movie" and ((candidate_season == 0 and expected_season != 0) or any(
            variety.uncertain_part(n) for n in (target_title, suggestion_title) if n)):
        return IdentityVerificationResult(False, "target_file_missing", "特别篇或目标分段未确认", False, False, False)
    if periods:
        required_ep = variety.period_of(target_title) or variety.period_of(suggestion_title) or candidate_episode
        required_part = variety.part_of(target_title) or variety.part_of(suggestion_title)
        selected = variety.target_periods(periods, expected_season if expected_season is not None else candidate_season, required_ep, required_part)
        if not selected or required_ep != candidate_episode:
            return IdentityVerificationResult(False, "target_file_missing", "未确认目标期号或分段", False, False, False)
        season_source = selected[0].season_source
        if any(r.season_source == "ambiguous" for r in selected):
            return IdentityVerificationResult(False, "season_ambiguous", "目录与文件季号冲突，未自动切换",
                                              False, False, True, conflict=True, season_source="ambiguous")
        if any(r.season is None for r in selected):
            return IdentityVerificationResult(False, "season_unconfirmed", "预览成功，但无法确认所属季号（未自动切换）",
                                              False, False, True, season_source="unconfirmed")
        if any(r.season != (expected_season if expected_season is not None else candidate_season) or r.season == 0 for r in selected):
            return IdentityVerificationResult(False, "season_mismatch", "目标分段所属季号不符",
                                              False, False, True, season_source=season_source)
        main_files = [r.name for r in selected]
    confirmed_parts, unconfirmed_parts = _detect_variety_parts(main_files)
    if periods:
        parts = {r.part for r in selected}
        labels = {"upper": "上期", "middle": "中期", "lower": "下期"}
        confirmed_parts = tuple(v for k, v in labels.items() if k in parts)
        unconfirmed_parts = tuple(labels[k] for k in ("upper", "lower") if k not in parts and confirmed_parts)

    # 1. 内容反串剧与反串季校验
    content_check = evaluate_share_content_mismatch(
        tmdb_names=tmdb_names,
        share_title=share_title or None,
        root_dir_names=root_dirs,
        sample_names=sample_names,
        claimed_episode=claimed_episode,
        expected_aired_episodes=expected_aired_episodes,
        actual_video_count=video_count,
        actual_max_episode=max(actual_max_episode or 0, preview_max_episode(preview, season, mapper) or 0) or None,
        expected_season=season, preview=preview,
    )
    if content_check.blocked and not content_check.title_only:
        is_season_err = "season_contradiction" in str(content_check.reason or "")
        return IdentityVerificationResult(
            False,
            "season_mismatch" if is_season_err else "content_mismatch",
            "包内内容与目标作品或季号冲突，拒绝自动换链",
            not is_season_err,
            not is_season_err,
            True,
            confirmed_parts=confirmed_parts,
            unconfirmed_parts=unconfirmed_parts,
            conflict=True, failure_kind="confirmed_conflict",
        )

    # 2. 证据冲突检测：帖子声称季号 vs 包内显式季号冲突
    title_seasons = extract_explicit_seasons_from_texts([suggestion_title])
    pkg_seasons = extract_explicit_seasons_from_texts([share_title, *root_dirs, *main_files])
    if periods:
        pkg_seasons.update(r.season for r in selected)
    if title_seasons and pkg_seasons and not (title_seasons & pkg_seasons):
        return IdentityVerificationResult(
            False, "evidence_conflict", "帖子标题季号与网盘包内实际季号冲突，停留在候选列表",
            True, False, True, confirmed_parts=confirmed_parts, unconfirmed_parts=unconfirmed_parts, conflict=True,
        )

    # 3. 同季期/集核验
    if media_type != "movie":
        if expected_season is not None:
            failure = _check_expected_season(
                expected_season, candidate_season, pkg_seasons, from_unknown_bucket, confirmed_parts, unconfirmed_parts,
            )
            if failure is not None:
                return failure
        if candidate_episode is None or int(candidate_episode) <= 0:
            # 既无明确集号又无已确认期号，不能仅靠 4K/HDR/能打开就接管
            return IdentityVerificationResult(
                False, "insufficient_episode_evidence", "未能从目标文件确认具体集/期号，仅能打开链接不足以自动替换",
                True, False, True, confirmed_parts=confirmed_parts, unconfirmed_parts=unconfirmed_parts,
            )

    selected_file = _select_file(preview, main_files, media_type, season, candidate_episode, target_file, mapper)
    if not selected_file:
        return IdentityVerificationResult(False, "target_file_missing", "无法确认目标文件或目录包含多部作品",
                                          False, False, False)
    chosen = selected_file if isinstance(selected_file, list) else [selected_file]
    package = [share_title, *root_dirs]
    for row in chosen:
        package.extend(_path(row, preview).split("/"))
    if require_year_for_dated_share and not target_year and package_years(package):
        return IdentityVerificationResult(False, "target_year_unconfirmed", "无法核实目标作品年份，暂不能切换有年份标注的分享",
                                          False, True, True)
    if _package_year_conflict(package, target_year, media_type, season, tmdb_detail):
        return IdentityVerificationResult(False, "evidence_conflict", "分享标注的年份与目标作品或目标季不符",
                                          False, True, True, conflict=True, failure_kind="confirmed_conflict")
    if media_type == "tv" and tmdb_names and _foreign_episode_title([_name(r) for r in chosen], tmdb_names, tmdb_detail):
        return IdentityVerificationResult(False, "evidence_conflict", "正片文件标注的作品与目标不符",
                                          False, False, True, conflict=True, failure_kind="confirmed_conflict")
    if target_tmdb_id and not isinstance(selected_file, list):
        from app.services.share_identify import explicit_work_conflict
        if explicit_work_conflict(preview, selected_file, target_tmdb_id, media_type):
            return IdentityVerificationResult(False, "evidence_conflict", "文件标注的作品与目标不符",
                                              False, False, True, conflict=True, failure_kind="confirmed_conflict")
    if work_evidence is not None and (not isinstance(work_evidence, ShareWorkEvidence)
            or isinstance(selected_file, list) or not work_evidence.matches(
                preview, selected_file, target_tmdb_id, media_type, season, candidate_episode, target_year)):
        return IdentityVerificationResult(False, "evidence_conflict", "作品或季集与所选文件不符",
                                          False, False, True, conflict=True, failure_kind="confirmed_conflict")
    if not work_evidence:
        missing = (periods or tmdb_names) and not matches_work_name(package, tmdb_names or [])
        if missing or content_check.title_only:
            code = "insufficient_work_evidence" if missing else "content_mismatch"
            return IdentityVerificationResult(False, code, "分享中缺少匹配的作品名", False, True, True,
                                              confirmed_parts, unconfirmed_parts, season_source=season_source,
                                              target_file=None if isinstance(selected_file, list) else selected_file,
                                              failure_kind="title_only" if content_check.title_only else "")

    return IdentityVerificationResult(
        True, "verified", "已验明同作品、同季期/集且目标文件存在",
        True, True, True, confirmed_parts=confirmed_parts, unconfirmed_parts=unconfirmed_parts,
        season_source=season_source, work_evidence=work_evidence,
    )


@dataclass(slots=True)
class SearchIdentityVerifier:
    """同一轮搜索共用识别次数，已确认的作品仍要通过原有季集检查。"""

    db: Session
    target_tmdb_id: int | str | None
    allow_ai: bool = False
    remaining: int = 3
    deadline_mono: float | None = None

    def verify_candidate(
        self, *, actual_video_count: int, actual_max_episode: int | None, **kwargs,
    ) -> tuple[ContentCheckResult, IdentityVerificationResult]:
        # 整包最大集号可能不同于目标季选出的集号，两者都要检查。
        preview = kwargs["preview"]
        season = kwargs.get("expected_season")
        content = evaluate_share_content_mismatch(
            tmdb_names=kwargs["tmdb_names"], share_title=getattr(preview, "share_title", None),
            root_dir_names=getattr(preview, "root_dir_names", None) or [],
            sample_names=getattr(preview, "sample_names", None) or [],
            claimed_episode=kwargs.get("claimed_episode"), expected_aired_episodes=kwargs.get("expected_aired_episodes"),
            actual_video_count=actual_video_count, actual_max_episode=actual_max_episode,
            expected_season=season if season is not None else kwargs.get("candidate_season"), preview=preview,
        )
        result = self.verify(actual_max_episode=actual_max_episode, actual_video_count=actual_video_count, **kwargs)
        if content.title_only and result.verified_work_by_pyramid:
            content = replace(content, blocked=False, reason="")
        return content, result

    def verify(self, **kwargs) -> IdentityVerificationResult:
        kwargs["target_tmdb_id"] = self.target_tmdb_id
        result = verify_commit_identity(**kwargs)
        if result.verified and mixed_files(kwargs["preview"], self.db):
            return IdentityVerificationResult(False, "evidence_conflict", "包内文件指纹对应多部作品",
                                              False, True, True, conflict=True, failure_kind="confirmed_conflict")
        if result.verified or result.same_work or result.target_file is None or not self.target_tmdb_id:
            return result
        from app.db.session import sqlite_session_holds_write_lock
        if self.remaining <= 0 or (self.deadline_mono is not None and time.monotonic() >= self.deadline_mono):
            return replace(result, failure_kind="transient_error", reason_code="budget_exhausted",
                           reason_message="本轮识别预算已用完")
        if sqlite_session_holds_write_lock(self.db):
            return replace(result, failure_kind="transient_error", reason_message="本轮暂时无法核验，请稍后重试")
        from app.services.share_identify import verify_share_work_via_pyramid

        self.remaining -= 1
        season = kwargs.get("expected_season")
        evidence, status = verify_share_work_via_pyramid(
            self.db, preview=kwargs["preview"], target_tmdb_id=self.target_tmdb_id,
            tmdb_names=kwargs["tmdb_names"], media_type=kwargs.get("media_type", "tv"), allow_ai=self.allow_ai,
            target_file=result.target_file, target_year=kwargs.get("target_year"),
            target_season=season if season is not None else kwargs.get("candidate_season"),
            target_episode=kwargs.get("candidate_episode"), mapper=kwargs.get("mapper"), deadline_mono=self.deadline_mono,
        )
        if not evidence:
            if status == "transient_error" and self.deadline_mono is not None and time.monotonic() >= self.deadline_mono:
                return replace(result, failure_kind=status, reason_code="budget_exhausted", reason_message="本轮识别预算已用完")
            conflict = status == "confirmed_conflict"
            message = "作品或季集与目标不符" if conflict else "暂时无法核实作品，请稍后重试"
            return replace(result, failure_kind=status, conflict=conflict, reason_message=message)
        return verify_commit_identity(**kwargs, work_evidence=evidence)


@dataclass(slots=True, frozen=True)
class BindingSnapshot:
    task_id: int
    shareurl: str
    binding_version: int
    shareurl_ban: str | None


def capture_binding_snapshot(task: Any) -> BindingSnapshot:
    extra = _parse_extra_json(getattr(task, "extra_json", None))
    auto_cfg = extra.get("auto_search") if isinstance(extra.get("auto_search"), dict) else {}
    return BindingSnapshot(
        task_id=int(getattr(task, "id", 0) or 0),
        shareurl=str(getattr(task, "shareurl", "") or "").strip(),
        binding_version=int(auto_cfg.get("binding_version") or 0),
        shareurl_ban=getattr(task, "shareurl_ban", None),
    )


def verify_binding_lock_before_switch(db: Session, task: Any, snapshot: BindingSnapshot, *, automatic=False) -> tuple[bool, str]:
    """门③ 提交前乐观版本锁核验：若并发任务或人工已修改主链接或 binding_version，立刻停止不覆写。"""
    tid = int(snapshot.task_id or 0)
    if tid <= 0:
        return True, "ok"
    from app.services.drama_writer_scope import guard_callbacks
    guard_callbacks(db, [tid])
    stmt = select(Task.shareurl, Task.extra_json).where(Task.id == tid).with_for_update()
    row = db.execute(stmt.execution_options(populate_existing=True)).first()
    if row is None:
        return False, "task_deleted"
    if automatic and manual_search_locked(row):
        return False, "manual_search_disabled"
    db_shareurl = str(row[0] or "").strip()
    db_extra = _parse_extra_json(row[1])
    db_auto = db_extra.get("auto_search") if isinstance(db_extra.get("auto_search"), dict) else {}
    db_ver = int(db_auto.get("binding_version") or 0)
    if db_shareurl != snapshot.shareurl or db_ver != snapshot.binding_version:
        return False, "binding_version_conflict"
    return True, "ok"


def build_repair_stage_state(
    *,
    candidate_found: bool = False,
    resource_ready: bool = False,
    binding_switched: bool = False,
    library_verified: bool = False,
    detail: dict[str, Any] | None = None,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """门③ 4 阶段状态拆分：找到候选 / 新资源已就绪 / 绑定已切 / 媒体库已验证。"""
    now = _now_iso()
    prev_stages = (existing.get("stages") if isinstance(existing, dict) else None) or {}
    flags = {
        "candidate_found": bool(candidate_found),
        "resource_ready": bool(resource_ready),
        "binding_switched": bool(binding_switched),
        "library_verified": bool(library_verified),
    }
    stages: dict[str, dict[str, Any]] = {}
    current_stage = "idle"
    for name in REPAIR_STAGES:
        prev = prev_stages.get(name) if isinstance(prev_stages.get(name), dict) else {}
        done = flags[name]
        stages[name] = {
            "done": done,
            "at": (prev.get("at") or now) if done else None,
        }
        if done:
            current_stage = name
    out = dict(existing) if isinstance(existing, dict) else {}
    out["stage"] = current_stage
    out["stages"] = stages
    out["updated_at"] = now
    if detail:
        out["detail"] = dict(detail)
    return out


def update_task_repair_stage(task: Any, stage_state: dict[str, Any]) -> None:
    extra = _parse_extra_json(getattr(task, "extra_json", None))
    auto_cfg = dict(extra.get("auto_search") or {}) if isinstance(extra.get("auto_search"), dict) else {}
    auto_cfg["repair_state"] = stage_state
    extra["auto_search"] = auto_cfg
    task.extra_json = json.dumps(extra, ensure_ascii=False)


def retry_library_verify_only(
    db: Session,
    task: Any,
    *,
    verify_fn: Callable[[], bool], cloud_saved=False, strm_generated=False,
) -> dict[str, Any]:
    """门③ 切完但媒体库未刷新时，仅重试媒体库验证/刷新，严禁重新转存或换链。"""
    extra = _parse_extra_json(getattr(task, "extra_json", None))
    auto_cfg = extra.get("auto_search") if isinstance(extra.get("auto_search"), dict) else {}
    rstate = auto_cfg.get("repair_state") if isinstance(auto_cfg.get("repair_state"), dict) else {}
    stages = rstate.get("stages") if isinstance(rstate.get("stages"), dict) else {}
    if not bool((stages.get("binding_switched") or {}).get("done")):
        return {"ok": False, "action": "noop", "reason": "binding_not_switched", "redispatched": False, "reswitched": False}
    if bool((stages.get("library_verified") or {}).get("done")):
        return {"ok": True, "action": "already_verified", "reason": "already_verified", "redispatched": False, "reswitched": False}

    verified = bool(verify_fn())
    new_state = build_repair_stage_state(
        candidate_found=True, resource_ready=cloud_saved or verified or bool((stages.get("resource_ready") or {}).get("done")),
        binding_switched=True, library_verified=verified, existing=rstate)
    new_state.update(cloud_saved=cloud_saved or bool(rstate.get("cloud_saved")),
                     strm_generated=strm_generated or bool(rstate.get("strm_generated")), library_confirmed=verified)
    update_task_repair_stage(task, new_state)
    db.flush()
    return {
        "ok": verified,
        "action": "library_verify_retried",
        "reason": "library_verified" if verified else "library_verify_pending",
        "stage": new_state["stage"],
        "redispatched": False,
        "reswitched": False,
    }


def reconcile_or_dispatch_transfer(
    db: Session,
    task: Any,
    *,
    candidate_url: str,
    target_path: str,
    dispatch_fn: Callable[[], dict[str, Any]],
    reconcile_fn: Callable[[dict[str, Any]], dict[str, Any]],
    operation: dict | None = None,
    reconcile_only: bool = False,
) -> dict[str, Any]:
    """超时先对账，禁止直接重派。"""
    extra = _parse_extra_json(getattr(task, "extra_json", None))
    from app.services.task_share_links import remember_landing
    from app.services.drama_cross_drive import valid_saved_fid
    auto_cfg = dict(extra.get("auto_search") or {}) if isinstance(extra.get("auto_search"), dict) else {}
    rstate = dict(auto_cfg.get("repair_state") or {}) if isinstance(auto_cfg.get("repair_state"), dict) else {}
    cand_key = canonical_share_key(candidate_url) or share_key(candidate_url) or redact_share_url_for_log(candidate_url)
    idem_key = f"{int(getattr(task, 'id', 0) or 0)}:{cand_key}:{str(target_path or '').strip()}"

    pending = rstate.get("pending_transfer") if isinstance(rstate.get("pending_transfer"), dict) else None
    if pending and pending.get("status") in {"dispatched", "receipt_timeout"}:
        if (pending.get("idempotency_key") != idem_key or pending.get("operation") != operation
                or int(pending.get("reconcile_attempts", 0)) >= 5):
            return dict(status="pending_reconcile", dispatched=False, reconciled=False, resource_ready=False)
        pending["reconcile_attempts"] = int(pending.get("reconcile_attempts", 0)) + 1
        rec = reconcile_fn(pending) or {}
        rec_state = str(rec.get("state") or "").strip().lower()
        if rec_state == "landed":
            remember_landing(db, task, candidate_url)
            rstate.pop("pending_transfer", None)
            new_state = build_repair_stage_state(
                candidate_found=True, resource_ready=True, binding_switched=False, library_verified=False,
                existing=rstate, detail={"reconciled": True},
            )
            update_task_repair_stage(task, new_state)
            db.flush()
            return {"status": "reconciled_ready", "dispatched": False, "reconciled": True, "resource_ready": True}
        if rec_state != "confirmed_absent":
            update_task_repair_stage(task, rstate)
            db.flush()
            # 仍在进行中或无法确认未落地：绝不重派发、绝不切旧绑定
            return {"status": "pending_reconcile", "dispatched": False, "reconciled": True, "resource_ready": False}
        # 仅当对账明确证实未落地时，才允许清掉旧挂起单并重派
        rstate.pop("pending_transfer", None)

        if reconcile_only:
            update_task_repair_stage(task, rstate)
            db.flush()
            return dict(status="confirmed_absent", dispatched=False, reconciled=True, resource_ready=False)

    pending_rec = {
        "operation": operation,
        "idempotency_key": idem_key,
        "share_key": cand_key,
        "url_redacted": redact_share_url_for_log(candidate_url),
        "target_path": str(target_path or "").strip(),
        "status": "dispatched",
        "dispatched_at": _now_iso(),
    }
    rstate["pending_transfer"] = pending_rec
    update_task_repair_stage(task, build_repair_stage_state(candidate_found=True, existing=rstate))
    db.flush()

    from app.services.drama_cross_progress import transfer_timeout
    try:
        res = dispatch_fn() or {}
    except Exception as exc:
        if not transfer_timeout(exc):
            raise
        pending_rec["status"] = "receipt_timeout"
        rstate["pending_transfer"] = pending_rec
        update_task_repair_stage(task, build_repair_stage_state(
            candidate_found=True, resource_ready=False, binding_switched=False, library_verified=False, existing=rstate,
        ))
        db.flush()
        # 外部回执超时：先做 1 次只读对账，绝不盲目重试派发
        rec = reconcile_fn(pending_rec) or {}
        if str(rec.get("state") or "").strip().lower() == "landed":
            remember_landing(db, task, candidate_url)
            rstate.pop("pending_transfer", None)
            update_task_repair_stage(task, build_repair_stage_state(
                candidate_found=True, resource_ready=True, binding_switched=False, library_verified=False,
                existing=rstate, detail={"reconciled": True},
            ))
            db.flush()
            return {"status": "reconciled_ready", "dispatched": True, "reconciled": True, "resource_ready": True}
        return {"status": "pending_reconcile", "dispatched": True, "reconciled": True, "resource_ready": False}

    if bool(res.get("ok")):
        if valid_saved_fid(res.get("saved_fid"), res.get("source_fid")) or res.get("state") == "landed":
            remember_landing(db, task, candidate_url)
        rstate.pop("pending_transfer", None)
        update_task_repair_stage(task, build_repair_stage_state(
            candidate_found=True, resource_ready=True, binding_switched=False, library_verified=False, existing=rstate,
        ))
        db.flush()
        return {"status": "ready", "dispatched": True, "reconciled": False, "resource_ready": True}

    if transfer_timeout(res) or classify_share_failure(str(res.get("message") or "")).category == "timeout":
        pending_rec["status"] = "receipt_timeout"
        rstate["pending_transfer"] = pending_rec
        update_task_repair_stage(task, build_repair_stage_state(
            candidate_found=True, resource_ready=False, binding_switched=False, library_verified=False, existing=rstate,
        ))
        db.flush()
        return {"status": "pending_reconcile", "dispatched": True, "reconciled": False, "resource_ready": False}

    rstate.pop("pending_transfer", None)
    update_task_repair_stage(task, build_repair_stage_state(candidate_found=True, existing=rstate))
    db.flush()
    return {"status": "failed", "dispatched": True, "reconciled": False, "resource_ready": False, "message": res.get("message")}


def verify_manual_candidate_selection(
    db: Session, task: Any, *,
    shareurl: str, preview: Any, tmdb_names: list[str],
    expected_season: int | None = None, candidate_season: int | None = None, candidate_episode: int | None = None,
    snapshot: BindingSnapshot | None = None, suggestion_title: str = "",
    target_year: int | None = None, tmdb_detail: dict[str, Any] | None = None,
    manual_override_work: bool = False, learn_alias: bool = False,
) -> tuple[bool, str, IdentityVerificationResult | None]:
    """门③ 手动选源保护：人工可以指定候选重验，但绝不能绕过身份核验和版本锁写入保护。"""
    if snapshot is not None:
        ok_lock, lock_reason = verify_binding_lock_before_switch(db, task, snapshot)
        if not ok_lock:
            return False, lock_reason, None

    media = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower() or "tv"
    target_year = target_year or work_year(tmdb_detail) or _task_work_year(task)
    id_res = verify_commit_identity(
        tmdb_names=tmdb_names,
        suggestion_title=suggestion_title or str(getattr(task, "taskname", "") or ""),
        preview=preview,
        expected_season=expected_season, candidate_season=candidate_season,
        candidate_episode=candidate_episode, media_type=media, target_tmdb_id=getattr(task, "tmdb_id", None),
        target_year=target_year, tmdb_detail=tmdb_detail,
        require_year_for_dated_share=bool(getattr(task, "tmdb_id", None)),
        expected_aired_episodes=estimate_expected_aired_episodes(tmdb_detail, media_type=media) if media == "tv" else None,
        claimed_episode=extract_progress(suggestion_title)[1] if media == "tv" else None,
        from_unknown_bucket=False,
    )
    if (manual_override_work is True and not id_res.verified and not id_res.conflict
            and id_res.same_season_or_period and id_res.target_file_exists and id_res.target_file is not None
            and (id_res.reason_code == "insufficient_work_evidence" or id_res.failure_kind == "title_only")
            and not mixed_files(preview, db)):
        if learn_alias is True:
            _learn_confirmed_share_alias(db, task, preview, id_res.target_file, tmdb_names, target_year)
        id_res = replace(id_res, verified=True, same_work=True, reason_code="manual_override_work",
                         reason_message="用户已确认作品，季集与目标文件通过核验", failure_kind="")
    if not id_res.verified:
        return False, id_res.reason_code, id_res
    return True, "ok", id_res


def resolve_effective_target_season(task: Any, explicit_target_season: int | None) -> int | None:
    """结合显式配置、auto_search.target_season、保存路径（如 /Season 04）与任务名中的唯一显式季号，防止同名异季错换。"""
    if explicit_target_season is not None and not isinstance(explicit_target_season, bool) and int(explicit_target_season) >= 0:
        return int(explicit_target_season)
    extra = _parse_extra_json(getattr(task, "extra_json", None))
    auto_cfg = extra.get("auto_search") if isinstance(extra.get("auto_search"), dict) else {}
    raw_as_sn = auto_cfg.get("target_season")
    if raw_as_sn is not None and not isinstance(raw_as_sn, bool):
        try:
            iv = int(raw_as_sn)
            if iv >= 0:
                return iv
        except (TypeError, ValueError):
            logger.debug("resolve_effective_target_season ignore non-int auto_search.target_season=%r", raw_as_sn)
    savepath = str(getattr(task, "savepath", "") or "").strip()
    if savepath:
        path_seasons = extract_explicit_seasons_from_texts([savepath])
        if len(path_seasons) == 1:
            return next(iter(path_seasons))
    name = str(getattr(task, "taskname", "") or "").strip()
    if name:
        seasons = extract_explicit_seasons_from_texts([name])
        if len(seasons) == 1:
            return next(iter(seasons))
    return None


def resolve_schedule_budget_for_task(
    auto_search: dict[str, Any] | None,
    *,
    emergency_repair: bool = False,
) -> PreviewScheduleBudget:
    """从任务 auto_search 配置解析预览分层预算（缺省走保守线上配额；支持测试显式配置如 6=3+2+1）。"""
    cfg = auto_search if isinstance(auto_search, dict) else {}
    raw = cfg.get("preview_budget") if isinstance(cfg.get("preview_budget"), dict) else {}
    default_total = 10
    default_explicit = 6 if emergency_repair else 8
    default_unknown = 3 if emergency_repair else 1
    default_reprobe = 1
    default_per_ch = 2

    def _pos(val: Any, fallback: int, minimum: int = 0) -> int:
        try:
            return max(minimum, int(val))
        except (TypeError, ValueError):
            return fallback

    return PreviewScheduleBudget(
        total_budget=_pos(raw.get("total"), default_total, 1),
        explicit_quota=_pos(raw.get("explicit"), default_explicit, 0),
        unknown_quota=_pos(raw.get("unknown"), default_unknown, 0),
        reprobe_quota=_pos(raw.get("reprobe"), default_reprobe, 0),
        max_per_channel=_pos(raw.get("max_per_channel"), default_per_ch, 1),
    )


def collect_rate_limited_drives(drives: set[str] | list[str]) -> set[str]:
    """查询当前处于限流/熔断冷却期的网盘集合（复验绝不绕过网盘限流）。"""
    from app.services.outbound_probe_coordinator import outbound_probe_coordinator

    limited: set[str] = set()
    for d in drives or ():
        dt = str(d or "").strip().lower()
        if dt and outbound_probe_coordinator.is_open(f"share:{dt}")[0]:
            limited.add(dt)
    return limited


_SHARE_URL_KEYS = frozenset({"shareurl", "old_shareurl", "new_shareurl", "from_shareurl", "to_shareurl", "url"})


def redact_detail_shareurls(value: Any) -> Any:
    """递归脱敏日志/响应结构中的完整分享链接与提取码（?pwd=），绝不裸落盘或明文返回。"""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            kl = str(k or "").lower()
            if kl in _SHARE_URL_KEYS and isinstance(v, str) and v.strip():
                out[k] = redact_share_url_for_log(v)
            else:
                out[k] = redact_detail_shareurls(v)
        return out
    if isinstance(value, list):
        return [redact_detail_shareurls(item) for item in value]
    if isinstance(value, tuple):
        return [redact_detail_shareurls(item) for item in value]
    return value


def build_whitebox_repair_report(
    *,
    search_stats: dict[str, Any] | None,
    dispositions: list[dict[str, Any]],
    replaced: bool,
    queued: bool = False,
    has_unpreviewed: bool = False,
    library_verified: bool = False,
    conflict_detected: bool = False,
) -> dict[str, Any]:
    """构建白盒 5 态结果与分阶段不重复计数报告（100% 脱敏，不含完整 URL/提取码）。"""
    stats = search_stats or {}
    stage_counts: dict[str, int] = {}
    for item in dispositions:
        disp = str(item.get("disposition") or "unknown")
        stage_counts[disp] = stage_counts.get(disp, 0) + 1

    fetched_total = int(stats.get("fetched_total") or len(dispositions))
    search_error = bool(
        stats.get("all_sources_circuit_open")
        or (fetched_total == 0 and (stats.get("budget_exhausted") or stats.get("fetch_timeout")))
    )

    if conflict_detected:
        outcome_state = OUTCOME_UNVERIFIED_OR_BUDGET
        user_message = "换链提交前检测到人工或并发修改，已保留最新绑定"
    elif replaced or queued:
        outcome_state = OUTCOME_REPLACEABLE_FOUND
        user_message = (
            "已换用可替换链接并完成媒体库验证"
            if library_verified
            else "已换用可替换链接，等待媒体库刷新验证"
        )
    elif search_error and not dispositions:
        outcome_state = OUTCOME_SEARCH_FAILED
        user_message = "搜索源暂时不可用或检索超时，未获取到候选"
    elif not dispositions and fetched_total == 0:
        outcome_state = OUTCOME_SEARCH_FAILED
        user_message = "未从搜索源找到任何候选链接"
    else:
        unverified_keys = {"unverified_budget_exhausted", "unverified_transient", "unverified_rate_limited", "channel_cooldown"}
        mismatch_keys = {"identity_mismatch", "downgrade_blocked", "not_higher"}
        invalid_keys = {"confirmed_invalid"}

        unverified_cnt = sum(stage_counts.get(k, 0) for k in unverified_keys)
        mismatch_cnt = sum(stage_counts.get(k, 0) for k in mismatch_keys)
        invalid_cnt = sum(stage_counts.get(k, 0) for k in invalid_keys)

        if has_unpreviewed or unverified_cnt > 0:
            outcome_state = OUTCOME_UNVERIFIED_OR_BUDGET
            user_message = (
                f"本轮预算已用完或部分候选因临时异常未完成验证（还有 {unverified_cnt} 条候选未验证）"
            )
        elif mismatch_cnt > 0:
            outcome_state = OUTCOME_IDENTITY_MISMATCH
            user_message = f"已校验 {mismatch_cnt} 条候选但内容或季集不匹配，已保留原链接"
        elif invalid_cnt > 0:
            outcome_state = OUTCOME_CONFIRMED_INVALID
            user_message = f"已搜到 {invalid_cnt} 条候选，但均已确认失效"
        else:
            outcome_state = OUTCOME_IDENTITY_MISMATCH
            user_message = "候选校验完成，暂未找到符合条件的替换链接"

    return {
        "outcome_state": outcome_state,
        "user_message": user_message,
        "total_dispositions": len(dispositions),
        "stage_counts": stage_counts,
        "has_unpreviewed_candidates": bool(has_unpreviewed or stage_counts.get("unverified_budget_exhausted", 0) > 0),
        "library_verified": bool(library_verified),
        "candidates": dispositions,
    }


def record_merged_channel_outcomes(
    db: Session,
    suggestion: dict[str, Any] | None,
    *,
    success: bool,
    reason: str | None = None,
    share_key_id: str | None = None,
    fallback_channel_key: str = "",
    skip_channel_key: str = "",
) -> None:
    """将内容缺陷或命中归因传播给同链合并的全部频道（不重复扣/奖跳过频道）。"""
    from app.services import drama_source_reputation

    attrs = (suggestion or {}).get("merged_attributions") or ([{"channel_key": fallback_channel_key}] if fallback_channel_key else [])
    channels = list(dict.fromkeys(
        str(a.get("channel_key") or "").strip()
        for a in attrs
        if isinstance(a, dict) and str(a.get("channel_key") or "").strip()
    ))
    for ck in channels:
        if skip_channel_key and ck == skip_channel_key:
            continue
        drama_source_reputation.record_channel_outcome(
            db, channel_key=ck, success=success, reason=reason, share_key_id=share_key_id,
        )


def check_transfer_ready_before_switch(
    db: Session,
    task: Any,
    *,
    extra: dict[str, Any],
    new_shareurl: str,
    transfer_dispatch_fn: Any,
    transfer_reconcile_fn: Any,
    search_stats: dict[str, Any] | None,
    dispositions: list[dict[str, Any]],
    has_unpreviewed: bool,
    current_season: int | None,
    current_episode: int | None,
) -> tuple[bool, dict[str, Any] | None]:
    """门③ 转存对账护栏：接入转存派发器或存在未结挂起单时，先对账/确认资源就绪才放行切链。"""
    as_cfg = extra.get("auto_search") if isinstance(extra.get("auto_search"), dict) else {}
    rstate = as_cfg.get("repair_state") if isinstance(as_cfg.get("repair_state"), dict) else {}
    pending = rstate.get("pending_transfer")
    has_pending = isinstance(pending, dict) and pending.get("status") in {"dispatched", "receipt_timeout"}
    if transfer_dispatch_fn is None and not has_pending:
        from app.services.drama_link_stability import same_share
        from app.services.drama_share_repair import undispatchable_backups
        if any(same_share(new_shareurl, url) for url in undispatchable_backups(db, task, None, None)):
            return False, dict(checked=True, updated=False, reason="backup_not_landed", resource_ready=False)
        return False, None
    tr_res = reconcile_or_dispatch_transfer(
        db, task, candidate_url=new_shareurl, target_path=str(getattr(task, "savepath", "") or ""),
        dispatch_fn=transfer_dispatch_fn or (lambda: {"ok": False, "message": "transfer_dispatch_unavailable"}),
        reconcile_fn=transfer_reconcile_fn or (lambda _pending: {"state": "in_progress"}),
    )
    if bool(tr_res.get("resource_ready")):
        return True, None
    report = build_whitebox_repair_report(
        search_stats=search_stats, dispositions=dispositions, replaced=False, has_unpreviewed=has_unpreviewed,
    )
    return False, {
        "checked": True, "updated": False, "reason": str(tr_res.get("status") or "pending_reconcile"),
        "resource_ready": False, "stage": "candidate_found", "outcome_state": OUTCOME_UNVERIFIED_OR_BUDGET, "repair_report": report,
        "current_season": current_season, "current_episode": current_episode, "db_changed": True,
    }
