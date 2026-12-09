"""Batch C3 Stage 2：监控整理纯规划模块（零 DB 写锁，可脱离数据库直接单测）。

职责：
1. 根据已装配的不可变 `OrganizePlanConfig` 对扫描出的待整理文件执行识别、分类与组级归一；
2. 统一计算普通剧集/电影及综艺 `slot` / `per_file` / `per_period` 集号与
   `variety_extra_policy`（`same_season` / `season00` / `exclude`）；
3. 产出确定性的 `list[PlannedFileDecision]`（包含源/目标路径、季集、槽位、NFO 元数据、
   skip/needs_confirm 原因与 `identified_json`），不执行任何数据库写操作或网盘写操作。
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait as futures_wait
from dataclasses import dataclass, field
import json
import logging
import os
import re
from typing import Any, Callable, Sequence

from app.services.monitor_organize import applier, classify, episode_seq, identify, naming, tmdb_season_matcher

logger = logging.getLogger(__name__)
_TMDB_INDEX_MISS = object()

# 分辨率优先级：洗版择优按 2160p > 1080p > 720p > 其它
_RESOLUTION_RANKS = {"2160p": 4, "1080p": 3, "720p": 2}
_RESOLUTION_ALIASES = {"4k": "2160p", "uhd": "2160p", "8k": "4320p"}
_RE_RESOLUTION = re.compile(r"(?<![A-Za-z0-9])(2160p|1080p|720p|480p|4k|uhd|8k)(?![A-Za-z0-9])", re.I)


def json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError) as exc:
        logger.debug("coerce int failed for %r: %s", value, exc)
        return None


def ext_of(name: str) -> str:
    return os.path.splitext(str(name or ""))[1].lower()


def resolution_rank(value: Any) -> int:
    """把屏幕尺寸（`state["screen_size"]` 或文件名）折算成优先级数值。"""
    text = str(value or "").strip().lower()
    if not text:
        return 0
    tokens = _RE_RESOLUTION.findall(text) or [text]
    for token in tokens:
        normalized = _RESOLUTION_ALIASES.get(token.lower(), token.lower())
        if normalized in _RESOLUTION_RANKS:
            return _RESOLUTION_RANKS[normalized]
    return 0


def decide_media_type(state: dict[str, Any], hint: str) -> str | None:
    media_type = state.get("media_type") or (hint if hint in ("movie", "tv") else None)
    return media_type if media_type in ("movie", "tv") else None


def need_confirm(state: dict[str, Any], media_type: str | None) -> tuple[bool, str]:
    """判断是否必须人工确认。"""
    if not state.get("title"):
        return True, "识别不出标题"
    if not media_type:
        return True, "识别不出媒体类型"
    if state.get("is_pack"):
        return True, "整季合集，需人工确认"
    if media_type == "tv" and state.get("season") is None:
        return True, "缺少季信息"
    if media_type == "tv" and state.get("episode") is None:
        return True, "缺少集信息"
    return False, ""


@dataclass(frozen=True)
class OrganizePlanConfig:
    """Stage 1 加载出的只读规划配置快照（无任何 DB Session 引用）。"""

    source_dir_path: str
    root_leaf: str
    root_title: str
    fallback_title: str
    apply_root: str
    action_type: str
    layout: str
    period_tag: bool
    task_media_type: str
    use_tmdb: bool
    ai_enabled: bool
    variety_episode_mode: str
    variety_extra_policy: str
    variety_extra_keywords: tuple[str, ...]
    rules_by_type: dict[str, list[Any]]
    templates: Any
    identify_rules: Any
    magic_regex_map: dict[str, dict[str, str]] = field(default_factory=dict)
    is_local_source: bool = False
    tv_special_policy: str = "season00"
    allow_hdr_variants_coexist: bool = False
    restore_disguised_iso: bool = False
    exclude_keywords: tuple[str, ...] = ()
    tmdb_season_skip_unmatched: bool = False


@dataclass
class PlannedFileDecision:
    """单个文件的确定性规划输出（纯数据，不绑定 ORM 会话）。"""

    record: Any
    file_record_id: int | None
    fid: str
    origin_name: str
    origin_path: str
    parent_rel: str
    size: int
    updated_at_raw: str
    action: str
    status: str
    media_type: str
    title: str
    year: int | None
    season: int | None
    episode: int | None
    tmdb_id: int | None
    category: str
    category_dir: str
    target_dir: str | None
    target_name: str | None
    identify_stage: str
    is_override: bool
    reason: str
    group_key: tuple[str, str]
    resolution_rank: int
    needs_confirm: bool
    is_manual_skip: bool = False
    is_variety_extra_excluded: bool = False
    identified_json: str | None = None
    plan_json_dict: dict[str, Any] | None = None
    dest_path: str | None = None
    state: dict[str, Any] = field(default_factory=dict)


@dataclass
class PlanStageResult:
    decisions: list[PlannedFileDecision]
    stopped: bool = False
    logs: list[str] = field(default_factory=list)


def normalize_prepared_groups(prepared: list[dict[str, Any]], *, log: list[str] | None = None) -> None:
    """R2-27 + R2-29 + v2.39.10: 同作品/同目录组级标题、年份与 TMDB ID 归一及同目录多数继承。

    防止 AI 兜底逐文件独立返回不同标题导致同一部剧的同一季被拆成多个目录；
    同时当同一非结构目录下 ≥50%（且至少 2 个）文件高置信度命中同一个剧集/综艺 TMDB ID 时，
    同目录下因无片名而未命中或类型为 None 的衍生文件（如 `加更版.mp4`、`纯享_03.mkv`）自动继承该作品。
    """
    # v2.39.10 防线 3 + v2.39.11 合集免疫 & ≥70% 高置信投票门槛
    from app.services.monitor_organize.identify_normalizers import is_no_vote_collection_dir

    dir_buckets: dict[str, list[dict[str, Any]]] = {}
    for entry in prepared:
        ov = entry.get("override")
        if ov is not None and (getattr(ov, "skip", False) or getattr(ov, "title", None)):
            continue
        record = entry.get("record")
        parent_rel = str(getattr(record, "parent_rel", "") or "").strip().replace("\\", "/")
        if not parent_rel:
            continue
        parent_leaf = parent_rel.rsplit("/", 1)[-1]
        if (
            not parent_leaf
            or identify.is_structural_or_library_dir(parent_leaf)
            or is_no_vote_collection_dir(parent_leaf)
        ):
            continue
        dir_buckets.setdefault(parent_rel.lower(), []).append(entry)

    for _dkey, d_members in dir_buckets.items():
        if len(d_members) < 2:
            continue
        votes: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for e in d_members:
            st = e.get("state") or {}
            tid = str(st.get("tmdb_id") or "").strip()
            mt = str(e.get("media_type") or st.get("media_type") or "").strip().lower()
            if tid and mt == "tv" and not st.get("needs_confirm"):
                votes.setdefault((mt, tid), []).append(e)
        if not votes:
            continue
        (win_mt, win_tid), win_entries = max(votes.items(), key=lambda kv: len(kv[1]))
        # 严格 ≥2/3 高置信投票门槛（且至少 2 个文件；拦截 50% 杂盘目录如 2/4，放行 2/3 或 3/4 同剧衍生文件）
        if len(win_entries) < 2 or (len(win_entries) * 3 < len(d_members) * 2):
            continue
        donor = win_entries[0]
        d_state = donor.get("state") or {}
        d_title = str(d_state.get("title") or "").strip()
        if not d_title or identify._is_residue_title(d_title):
            continue
        d_year = d_state.get("year")
        d_cat = donor.get("category")
        d_cat_dir = donor.get("category_dir")
        d_details = donor.get("details")
        inherited_cnt = 0
        for m in d_members:
            m_st = m.get("state") or {}
            if m_st.get("is_extra"):
                continue
            if str(m_st.get("tmdb_id") or "").strip():
                continue
            m_st["title"] = d_title
            m_st["tmdb_id"] = win_tid
            m_st["media_type"] = win_mt
            m["media_type"] = win_mt
            if d_year and not m_st.get("year"):
                m_st["year"] = d_year
            if d_details and not m.get("details"):
                m["details"] = d_details
            if d_cat and d_cat != "未分类" and (not m.get("category") or m.get("category") == "未分类"):
                m["category"] = d_cat
                m["category_dir"] = d_cat_dir or d_cat
            if m_st.get("season") is None and d_state.get("season") is not None:
                m_st["season"] = d_state.get("season")
            if m_st.get("needs_confirm") and (m_st.get("episode") is not None or m_st.get("period_no") is not None):
                m_st["needs_confirm"] = False
            m_st["reason"] = "；".join(filter(None, (m_st.get("reason"), f"同目录上下文继承→{d_title}(TMDB:{win_tid})")))
            m["work_key"] = f"{win_mt}|{d_title}"
            inherited_cnt += 1
        if inherited_cnt and log is not None:
            log.append(f"同目录上下文继承：为 {inherited_cnt} 个同目录衍生文件继承「{d_title}」(TMDB:{win_tid})")

    clusters: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in prepared:
        ov = entry.get("override")
        if ov is not None and (getattr(ov, "skip", False) or getattr(ov, "title", None)):
            continue
        state = entry.get("state") or {}
        media_type = str(entry.get("media_type") or state.get("media_type") or "").strip().lower()
        if media_type not in ("tv", "movie"):
            continue
        record = entry.get("record")
        parent_rel = str(getattr(record, "parent_rel", "") or "").strip().replace("\\", "/")
        parent_leaf = parent_rel.rsplit("/", 1)[-1] if parent_rel else ""
        parent_is_structural = (not parent_leaf) or identify.is_structural_or_library_dir(parent_leaf)
        parent_work = str(entry.get("parent_work_title") or "").strip()
        if parent_work:
            ckey = f"work:{identify._normalize_for_compare(parent_work)}"
        elif parent_rel and not parent_is_structural and media_type == "tv":
            ckey = f"dir:{parent_rel.lower()}"
        elif state.get("tmdb_id"):
            ckey = f"tmdb:{state.get('tmdb_id')}"
        else:
            norm_t = identify._normalize_for_compare(str(state.get("title") or ""))
            if not norm_t:
                continue
            ckey = f"title:{norm_t}"
        clusters.setdefault((media_type, ckey), []).append(entry)

    for (_mt, _ckey), members in clusters.items():
        if len(members) < 2:
            continue

        def _anchor_rank(e: dict[str, Any]) -> tuple[Any, ...]:
            st = e.get("state") or {}
            title = str(st.get("title") or "").strip()
            valid_title = bool(title) and not identify._is_residue_title(title)
            has_tmdb = 1 if st.get("tmdb_id") else 0
            stage = str(st.get("stage") or "")
            stage_score = 3 if stage == "tmdb" else (2 if stage == "ai" else (1 if stage == "rule" else 0))
            conf = float(st.get("confidence") or 0.0)
            has_cjk = 1 if any("\u4e00" <= ch <= "\u9fff" for ch in title) else 0
            has_year = 1 if st.get("year") else 0
            return (1 if valid_title else 0, has_tmdb, stage_score, round(conf, 3), has_cjk, has_year, len(title))

        anchor = max(members, key=_anchor_rank)
        a_state = anchor.get("state") or {}
        a_title = str(a_state.get("title") or "").strip()
        if not a_title or identify._is_residue_title(a_title):
            continue
        a_year = a_state.get("year")
        a_tmdb_id = a_state.get("tmdb_id")
        a_cat = anchor.get("category")
        a_cat_dir = anchor.get("category_dir")
        unified_count = 0

        for member in members:
            m_state = member.get("state") or {}
            m_title = str(m_state.get("title") or "").strip()
            changed = False
            if m_title != a_title:
                m_state["title"] = a_title
                changed = True
            if a_year and not m_state.get("year"):
                m_state["year"] = a_year
                changed = True
            if a_tmdb_id and not m_state.get("tmdb_id"):
                m_state["tmdb_id"] = a_tmdb_id
                changed = True
            if a_cat and a_cat != "未分类" and (not member.get("category") or member.get("category") == "未分类"):
                member["category"] = a_cat
                member["category_dir"] = a_cat_dir or a_cat
                changed = True
            if changed and m_state.get("needs_confirm") and not a_state.get("needs_confirm"):
                if member.get("media_type") == "tv" and m_state.get("has_explicit_episode"):
                    m_state["needs_confirm"] = False
            if changed:
                unified_count += 1
                m_state["reason"] = (
                    (str(m_state.get("reason") or "") + "；" if m_state.get("reason") else "")
                    + f"组级归一→{a_title}"
                )
            member["work_key"] = f"{member.get('media_type') or 'unknown'}|{a_title}"

        if unified_count and log is not None:
            log.append(f"组级归一：将 {unified_count}/{len(members)} 个同组文件标题统一为「{a_title}」")


def resolve_variety_extra_decision(
    *,
    file_name: str,
    media_type: str | None,
    state: dict[str, Any],
    category: str,
    category_dir: str,
    locked_ov: Any,
    variety_extra_policy: str,
    variety_extra_keywords: Sequence[str],
    season_value: int | None,
) -> tuple[int | None, str]:
    """v2.38.4 (Issue #4): 判定综艺加更/衍生版策略（same_season / season00 / exclude）。

    返回 `(new_season_value, excluded_reason)`。
    """
    if media_type != "tv" or state.get("is_pack") or locked_ov is not None:
        return season_value, ""
    if variety_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_SAME_SEASON:
        return season_value, ""

    version_tag_value = str(state.get("version_tag") or "").strip()
    is_variety_candidate = (
        episode_seq.has_variety_slot_signal(state)
        or "综艺" in str(category or "")
        or "综艺" in str(category_dir or "")
    )
    if not is_variety_candidate:
        return season_value, ""

    is_extra_hit, matched_extra_kw = episode_seq.is_variety_extra_file(
        file_name,
        version_tag=version_tag_value,
        extra_keywords=list(variety_extra_keywords) if variety_extra_keywords else None,
    )
    if not is_extra_hit:
        return season_value, ""

    if variety_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_EXCLUDE:
        return season_value, f"综艺加更/衍生版按策略排除不入库（命中：{matched_extra_kw}）"
    if variety_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_SEASON00:
        state["original_season"] = season_value if (season_value is not None and season_value > 0) else 1
        state["variety_extra_special"] = True
        state["season"] = 0
        return 0, ""
    return season_value, ""


def resolve_tv_episode_number(
    *,
    entry: dict[str, Any],
    state: dict[str, Any],
    locked_ov: Any,
    variety_episode_mode: str,
    season_value: int | None,
    episode_value: int | None,
    ep_seq: int | None,
    used_slots: dict[tuple[str, int], set[int]],
) -> tuple[int | None, int | None, int | None, bool]:
    """按集号口径计算剧集/综艺最终 `(season_value, episode_value, ep_seq, is_slot_episode)`。"""
    period_no = to_int(state.get("period_no"))
    date_period = to_int(state.get("date_period"))
    part_value = str(state.get("part") or "").strip()
    version_tag_value = str(state.get("version_tag") or "").strip()
    has_explicit_episode = bool(state.get("has_explicit_episode"))
    is_slot_episode = False

    if locked_ov is None or getattr(locked_ov, "episode", None) is None:
        # 电视剧/动漫独立特别篇（OVA/SP/番外/前传/总集篇/半集）严禁误用综艺 4 位槽位号
        is_non_variety_special = bool(state.get("is_special")) and not bool(state.get("is_variety"))
        has_variety_sig = (not is_non_variety_special) and episode_seq.has_variety_slot_signal(state)
        if variety_episode_mode == episode_seq.VARIETY_EPISODE_MODE_SLOT and has_variety_sig:
            slot_sn = season_value if season_value is not None else 1
            slot_bucket = used_slots.setdefault((str(entry.get("work_key") or ""), slot_sn), set())
            persisted_slot = (
                to_int(entry.get("seq"))
                if (entry.get("key") and entry.get("key") == entry.get("episode_key"))
                else None
            )
            if persisted_slot is not None:
                slot_val = persisted_slot
            else:
                slot_val = episode_seq.compute_variety_slot_episode(
                    period_no=period_no,
                    date_period=date_period,
                    part=part_value,
                    version_tag=version_tag_value,
                )
                if slot_val is not None:
                    while slot_val in slot_bucket:
                        slot_val += 1
            if slot_val is not None:
                slot_bucket.add(slot_val)
                episode_value = slot_val
                ep_seq = slot_val
                is_slot_episode = True
                state["episode"] = slot_val
        elif variety_episode_mode == episode_seq.VARIETY_EPISODE_MODE_PER_FILE and has_variety_sig and ep_seq is not None:
            episode_value = ep_seq
            state["episode"] = ep_seq
        elif has_explicit_episode:
            if period_no:
                episode_value = period_no
            elif episode_value is None and date_period:
                episode_value = date_period
        else:
            if period_no:
                episode_value = period_no
            elif ep_seq is not None:
                episode_value = ep_seq

    if episode_value is not None and season_value is None:
        season_value = 1
        state["season"] = 1

    return season_value, episode_value, ep_seq, is_slot_episode


def _build_manual_skip_decision(
    *,
    record: Any,
    locked_ov: Any,
    origin_path: str,
    media_type: str | None,
    category: str,
    category_dir: str,
    state: dict[str, Any],
) -> PlannedFileDecision:
    rec_name = str(getattr(record, "name", "") or "")
    note = getattr(locked_ov, "note", None)
    return PlannedFileDecision(
        record=record,
        file_record_id=getattr(record, "id", None),
        fid=str(getattr(record, "fid", "") or ""),
        origin_name=rec_name,
        origin_path=origin_path,
        parent_rel=str(getattr(record, "parent_rel", "") or ""),
        size=int(getattr(record, "size", 0) or 0),
        updated_at_raw=str(getattr(record, "updated_at_raw", "") or ""),
        action="skip",
        status="skipped",
        media_type=getattr(locked_ov, "media_type", None) or "",
        title=str(getattr(locked_ov, "title", None) or rec_name)[:500],
        year=getattr(locked_ov, "year", None),
        season=getattr(locked_ov, "season", None),
        episode=getattr(locked_ov, "episode", None),
        tmdb_id=getattr(locked_ov, "tmdb_id", None),
        category=category,
        category_dir=category_dir,
        target_dir=None,
        target_name=None,
        identify_stage="manual",
        is_override=True,
        reason=f"人工已跳过（{note}）" if note else "人工已跳过/移出计划",
        group_key=(media_type or "unknown", f"#{rec_name}"),
        resolution_rank=0,
        needs_confirm=False,
        is_manual_skip=True,
        state=state,
    )


def _resolve_target_action(
    *,
    plan: Any,
    config: OrganizePlanConfig,
    parent_rel: str,
    category: str,
    category_dir: str,
    needs_confirm_flag: bool,
    reason: str,
    variety_extra_excluded_reason: str,
) -> tuple[str, str, str | None, str | None, str, str]:
    """根据命名计划与加更排除原因，推导 (action, status, target_dir, target_name, final_reason, final_category)。"""
    if variety_extra_excluded_reason:
        return "none", "skipped", None, None, variety_extra_excluded_reason, category
    if plan is not None:
        if config.action_type == "rename":
            rel_dir = parent_rel.strip("/")
        else:
            rel_dir = "/".join(
                naming.derive_dir_parts(
                    layout=config.layout,
                    category=category_dir,
                    folder_name=plan.folder_name,
                    season_folder=plan.season_folder,
                    source_parent_rel=parent_rel,
                )
            )
        return (
            "none" if needs_confirm_flag else config.action_type,
            "needs_confirm" if needs_confirm_flag else "planned",
            rel_dir,
            plan.file_name,
            reason,
            category,
        )
    return "none", "needs_confirm", None, None, reason or "未识别", ""


def _build_name_plan_for_entry(
    *,
    state: dict[str, Any],
    media_type: str | None,
    payload: Any,
    rec_name: str,
    category_dir: str,
    season_value: int | None,
    episode_value: int | None,
    period_no: int | None,
    part_value: str,
    version_tag_value: str,
    is_slot_episode: bool,
    config: OrganizePlanConfig,
) -> Any:
    if not (state.get("title") and media_type):
        return None
    tags: list[str] = []
    if config.period_tag and period_no is not None and period_no > 0:
        tags.append(f"第{period_no}期")
    if payload is not None:
        tags.extend(identify.suffix_tags(payload))
    if config.allow_hdr_variants_coexist:
        from app.services.media_tags import hdr_bucket_for_coexist

        hdr_tag = hdr_bucket_for_coexist(rec_name)
        if hdr_tag and hdr_tag not in tags:
            tags.append(hdr_tag)
    plan = naming.build_name_plan(
        media_type=media_type,
        title=str(state["title"]),
        year=to_int(state.get("year")),
        season=season_value,
        episode=episode_value,
        ext=ext_of(rec_name),
        category=category_dir,
        tmdb_id=state.get("tmdb_id"),
        templates=config.templates,
        identify_rules=config.identify_rules,
        suffix_tags=tags,
        period_no=period_no,
        part=part_value,
        variant=version_tag_value,
        slot_episode=is_slot_episode,
        origin_name=rec_name,
        magic_regex_map=config.magic_regex_map,
    )
    # v2.39.11: 支持 Emby 原生合集跨集命名 S01E01-E02 及电影双盘 - cd1
    if plan is not None and not state.get("needs_confirm"):
        ep_range = str(state.get("episode_range") or "").strip()
        if media_type == "tv" and ep_range and "-" in ep_range and season_value is not None:
            r_parts = ep_range.split("-", 1)
            if r_parts[0].isdigit() and r_parts[1].isdigit():
                ep_s, ep_e = int(r_parts[0]), int(r_parts[1])
                old_se = f"S{int(season_value):02d}E{ep_s:02d}"
                new_se = f"S{int(season_value):02d}E{ep_s:02d}-E{ep_e:02d}"
                if old_se in plan.file_name and new_se not in plan.file_name:
                    plan = naming.NamePlan(
                        folder_name=plan.folder_name,
                        season_folder=plan.season_folder,
                        file_name=naming.truncate_filename_utf8(plan.file_name.replace(old_se, new_se, 1)),
                    )
        elif media_type == "movie" and part_value.upper().startswith(("CD", "DISC", "PART")):
            disc_tag = part_value.lower()
            base_f, ext_f = os.path.splitext(plan.file_name)
            if f"- {disc_tag}" not in base_f.lower():
                plan = naming.NamePlan(
                    folder_name=plan.folder_name,
                    season_folder=plan.season_folder,
                    file_name=naming.truncate_filename_utf8(f"{base_f} - {disc_tag}{ext_f}"),
                )
    return plan


def _resolve_tmdb_season_for_entry(
    *,
    entry: dict[str, Any],
    state: dict[str, Any],
    media_type: str | None,
    category: str,
    category_dir: str,
    locked_ov: Any,
    rec_name: str,
    parent_rel: str,
    season_value: int | None,
    episode_value: int | None,
    config: OrganizePlanConfig,
    tmdb_index_cache: dict[int, Any] | None,
    fetch_override_details: Callable[..., Any] | None,
) -> tuple[bool, int | None, int | None, str | None, str, bool, str]:
    """在 `tmdb_season` 模式下为单条待整理文件执行 TMDB 全季（含 Season 0）匹配。

    返回 `(handled, season_value, episode_value, file_override, excluded_reason, needs_confirm, confirm_reason)`。
    """
    is_tmdb_season_candidate = (
        config.variety_episode_mode == episode_seq.VARIETY_EPISODE_MODE_TMDB_SEASON
        and media_type == "tv"
        and locked_ov is None
        and not state.get("is_pack")
        and (
            episode_seq.has_variety_slot_signal(state)
            or bool(state.get("is_variety"))
            or "综艺" in str(category or "")
            or "综艺" in str(category_dir or "")
        )
    )
    if not is_tmdb_season_candidate:
        return False, season_value, episode_value, None, "", False, ""

    tid_key = to_int(state.get("tmdb_id")) or 0
    show_title = str(state.get("title") or "").strip()
    idx_obj: Any = None
    if tmdb_index_cache is not None and tid_key > 0 and tid_key in tmdb_index_cache:
        cached_idx = tmdb_index_cache[tid_key]
        if cached_idx is _TMDB_INDEX_MISS:
            return False, season_value, episode_value, None, "", False, ""
        idx_obj = cached_idx

    if idx_obj is None:
        details_obj = entry.get("details")
        seasons_full = details_obj.get("seasons_full") if isinstance(details_obj, dict) else None
        if (
            (not isinstance(seasons_full, list) or not seasons_full)
            and tid_key > 0
            and fetch_override_details is not None
        ):
            try:
                full_details = fetch_override_details(media_type="tv", tmdb_id=tid_key)
            except Exception as exc:
                logger.debug("tmdb_season lazy detail fetch failed tmdb_id=%s: %s", tid_key, exc)
                full_details = None
            if isinstance(full_details, dict):
                seasons_full = full_details.get("seasons_full")
                if not show_title:
                    show_title = str(full_details.get("name") or full_details.get("original_name") or "").strip()
        if isinstance(seasons_full, list) and seasons_full:
            idx_obj = tmdb_season_matcher.TmdbEpisodeIndex(seasons_full, show_title=show_title)
            if idx_obj.all_episodes:
                if tmdb_index_cache is not None and tid_key > 0:
                    tmdb_index_cache[tid_key] = idx_obj
            else:
                if tmdb_index_cache is not None and tid_key > 0:
                    tmdb_index_cache[tid_key] = _TMDB_INDEX_MISS
                return False, season_value, episode_value, None, "", False, ""
        else:
            if tmdb_index_cache is not None and tid_key > 0:
                tmdb_index_cache[tid_key] = _TMDB_INDEX_MISS
            return False, season_value, episode_value, None, "", False, ""

    if not getattr(idx_obj, "all_episodes", None):
        return False, season_value, episode_value, None, "", False, ""

    mres = tmdb_season_matcher.match_file_to_tmdb_episode(
        idx_obj,
        rec_name,
        parent_dir=parent_rel,
    )
    s00_pad = 3 if idx_obj.max_episode_in_season(0) >= 100 else 2
    if mres.matched and mres.season is not None and mres.episode is not None and not mres.needs_confirm:
        if mres.season == 0 and config.variety_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_EXCLUDE:
            excluded_reason = f"TMDB 命中 Season 0 特别篇（S00E{mres.episode:0{s00_pad}d}），按排除策略跳过"
            return True, season_value, episode_value, None, excluded_reason, False, ""
        sv = int(mres.season)
        ev = int(mres.episode)
        state["season"] = sv
        state["episode"] = ev
        state["needs_confirm"] = False
        min_w = s00_pad if sv == 0 else 2
        file_override = tmdb_season_matcher.format_tmdb_season_filename(
            show_title=show_title or "video",
            season=sv,
            episode=ev,
            air_date=mres.tmdb_air_date or mres.parsed_date,
            tmdb_title=mres.tmdb_title,
            quality=mres.quality,
            ext=ext_of(rec_name) or ".mp4",
            min_ep_width=min_w,
        )
        hit_note = (
            f"TMDB 全季精准命中 S{sv:02d}E{ev:0{min_w}d}"
            + (f"《{mres.tmdb_title}》" if mres.tmdb_title else "")
            + f"（{int(round(mres.confidence * 100))}%）"
        )
        state["reason"] = f"{state.get('reason')}；{hit_note}" if state.get("reason") else hit_note
        return True, sv, ev, file_override, "", False, ""

    # v2.60.4: 仅跳过真正 0 候选未匹配项（mres.season is None or mres.episode is None），
    # 有候选但因同日多集/置信度略低触发 needs_confirm 的正片严禁跳过，保留人工确认保护
    if config.tmdb_season_skip_unmatched and (mres.season is None or mres.episode is None):
        skip_note = "TMDB 全季未匹配到任何候选剧集（跳过）"
        state["needs_confirm"] = False
        state["reason"] = f"{state.get('reason')}；{skip_note}" if state.get("reason") else skip_note
        return True, season_value, episode_value, None, skip_note, False, ""

    state["needs_confirm"] = True
    sv_out = int(mres.season) if mres.season is not None else season_value
    ev_out = int(mres.episode) if mres.episode is not None else episode_value
    if mres.season is not None:
        state["season"] = sv_out
    if mres.episode is not None:
        state["episode"] = ev_out
    cand_hint = ""
    if mres.season is not None and mres.episode is not None:
        cw = s00_pad if mres.season == 0 else 2
        cand_hint = f"（候选 S{mres.season:02d}E{mres.episode:0{cw}d} {mres.tmdb_title}，置信度 {int(round(mres.confidence * 100))}%）"
    miss_note = "；".join(mres.reasons) + cand_hint
    state["reason"] = f"{state.get('reason')}；{miss_note}" if state.get("reason") else miss_note
    return True, sv_out, ev_out, None, "", True, "TMDB 全季匹配置信度不足或存在相近候选，需人工确认"


def _build_single_decision(
    entry: dict[str, Any],
    *,
    config: OrganizePlanConfig,
    seq_map: dict[Any, tuple[int | None, str]],
    used_slots: dict[tuple[str, int], set[int]],
    tmdb_index_cache: dict[int, Any] | None = None,
    fetch_override_details: Callable[..., Any] | None = None,
) -> PlannedFileDecision:
    record = entry["record"]
    payload = entry["payload"]
    state = entry["state"]
    media_type = entry["media_type"]
    rule_reason = entry["rule_reason"]
    category = entry["category"]
    category_dir = entry["category_dir"]
    locked_ov = entry.get("override")

    origin_path = applier.norm_join(config.source_dir_path, getattr(record, "rel_path", "") or "")
    rec_id = getattr(record, "id", None)
    rec_fid = str(getattr(record, "fid", "") or "")
    rec_name = str(getattr(record, "name", "") or "")
    parent_rel = str(getattr(record, "parent_rel", "") or "")

    if locked_ov is not None and getattr(locked_ov, "skip", False):
        return _build_manual_skip_decision(
            record=record,
            locked_ov=locked_ov,
            origin_path=origin_path,
            media_type=media_type,
            category=category,
            category_dir=category_dir,
            state=state,
        )

    exclude_kw_hit = str(entry.get("exclude_keyword_hit") or "").strip()
    if exclude_kw_hit and locked_ov is None:
        skip_reason = f"命中任务排除关键词「{exclude_kw_hit}」跳过"
        return PlannedFileDecision(
            record=record,
            file_record_id=rec_id,
            fid=rec_fid,
            origin_name=rec_name,
            origin_path=origin_path,
            parent_rel=parent_rel,
            size=int(getattr(record, "size", 0) or 0),
            updated_at_raw=str(getattr(record, "updated_at_raw", "") or ""),
            action="skip",
            status="skipped",
            media_type=media_type or "",
            title=str(state.get("title") or rec_name)[:500],
            year=None,
            season=None,
            episode=None,
            tmdb_id=None,
            category=category or "未分类",
            category_dir=category_dir or "未分类",
            target_dir=None,
            target_name=None,
            identify_stage="rule",
            is_override=False,
            reason=skip_reason,
            group_key=(media_type or "unknown", f"#{rec_name}"),
            resolution_rank=0,
            needs_confirm=False,
            is_manual_skip=False,
            is_variety_extra_excluded=True,
            identified_json=json_dumps(state),
            plan_json_dict={
                "category": category or "未分类",
                "target_dir": None,
                "target_name": None,
                "action": "skip",
                "needs_confirm": False,
            },
            dest_path=None,
            state=state,
        )

    ep_seq, ep_key = seq_map.get(rec_id, (None, entry["episode_key"]))
    season_value = to_int(state.get("season"))
    episode_value = to_int(state.get("episode"))
    period_no = to_int(state.get("period_no"))
    part_value = str(state.get("part") or "").strip()
    version_tag_value = str(state.get("version_tag") or "").strip()

    (
        tmdb_season_handled,
        season_value,
        episode_value,
        tmdb_season_file_override,
        variety_extra_excluded_reason,
        tmdb_season_needs_confirm,
        tmdb_season_confirm_reason,
    ) = _resolve_tmdb_season_for_entry(
        entry=entry,
        state=state,
        media_type=media_type,
        category=category,
        category_dir=category_dir,
        locked_ov=locked_ov,
        rec_name=rec_name,
        parent_rel=parent_rel,
        season_value=season_value,
        episode_value=episode_value,
        config=config,
        tmdb_index_cache=tmdb_index_cache,
        fetch_override_details=fetch_override_details,
    )

    if not tmdb_season_handled:
        season_value, variety_extra_excluded_reason = resolve_variety_extra_decision(
            file_name=rec_name,
            media_type=media_type,
            state=state,
            category=category,
            category_dir=category_dir,
            locked_ov=locked_ov,
            variety_extra_policy=config.variety_extra_policy,
            variety_extra_keywords=config.variety_extra_keywords,
            season_value=season_value,
        )

    # v2.39.11: 电视剧/动漫独立特别篇（OVA/OAD/SP/番外/前传/总集篇/半集）策略（season00 / same_season / exclude）
    if (
        not tmdb_season_handled
        and not variety_extra_excluded_reason
        and locked_ov is None
        and media_type == "tv"
        and bool(state.get("is_special"))
        and not bool(state.get("is_variety"))
    ):
        sp_pol = str(config.tv_special_policy or "season00").strip().lower()
        if sp_pol == "exclude":
            variety_extra_excluded_reason = f"剧集/动漫特别篇按策略排除不入库（{state.get('special_tag') or 'Special'}）"
        elif sp_pol == "same_season":
            orig_sn = to_int(state.get("original_season"))
            season_value = orig_sn if (orig_sn is not None and orig_sn > 0) else 1
            state["season"] = season_value
        else:
            season_value = 0
            state["season"] = 0

    is_slot_episode = False
    if not tmdb_season_handled and media_type == "tv" and not state.get("is_pack"):
        season_value, episode_value, ep_seq, is_slot_episode = resolve_tv_episode_number(
            entry=entry,
            state=state,
            locked_ov=locked_ov,
            variety_episode_mode=config.variety_episode_mode,
            season_value=season_value,
            episode_value=episode_value,
            ep_seq=ep_seq,
            used_slots=used_slots,
        )

    plan = _build_name_plan_for_entry(
        state=state,
        media_type=media_type,
        payload=payload,
        rec_name=rec_name,
        category_dir=category_dir,
        season_value=season_value,
        episode_value=episode_value,
        period_no=period_no,
        part_value=part_value,
        version_tag_value=version_tag_value,
        is_slot_episode=is_slot_episode,
        config=config,
    )
    if plan is not None and tmdb_season_file_override:
        plan = naming.NamePlan(
            folder_name=plan.folder_name,
            season_folder=f"Season {int(season_value):02d}" if season_value is not None else plan.season_folder,
            file_name=tmdb_season_file_override,
        )

    if locked_ov is not None:
        needs_confirm_flag = (
            not state.get("title")
            or media_type not in ("movie", "tv")
            or (media_type == "tv" and (season_value is None or episode_value is None))
        )
        confirm_reason = "人工覆盖信息不完整" if needs_confirm_flag else ""
    else:
        needs_confirm_flag, confirm_reason = need_confirm(state, media_type)
        if tmdb_season_needs_confirm:
            needs_confirm_flag = True
            confirm_reason = confirm_reason or tmdb_season_confirm_reason or "TMDB 全季匹配置信度不足或存在相近候选，需人工确认"
    if plan is None:
        needs_confirm_flag = True
        confirm_reason = confirm_reason or "无法生成目标路径"

    reason = "；".join(text for text in (state.get("reason") or "", rule_reason, confirm_reason) if text)
    action, status, target_dir, target_name, final_reason, final_category = _resolve_target_action(
        plan=plan,
        config=config,
        parent_rel=parent_rel,
        category=category,
        category_dir=category_dir,
        needs_confirm_flag=needs_confirm_flag,
        reason=reason,
        variety_extra_excluded_reason=variety_extra_excluded_reason,
    )

    identified_json = json_dumps(state)
    if ep_seq is not None:
        identified_json = episode_seq.merge_persisted(identified_json, seq=ep_seq, key=ep_key)

    group_label = parent_rel.strip() if entry.get("parent_work_title") else f"#{state.get('title') or rec_name}"
    plan_json_dict = {
        "category": category,
        "target_dir": target_dir,
        "target_name": target_name,
        "action": action,
        "needs_confirm": needs_confirm_flag,
    }
    dest_path = applier.norm_join(config.apply_root, target_dir or "", target_name or "") if (plan and target_name) else None

    return PlannedFileDecision(
        record=record,
        file_record_id=rec_id,
        fid=rec_fid,
        origin_name=rec_name,
        origin_path=origin_path,
        parent_rel=parent_rel,
        size=int(getattr(record, "size", 0) or 0),
        updated_at_raw=str(getattr(record, "updated_at_raw", "") or ""),
        action=action,
        status=status,
        media_type=media_type or "",
        title=str(state.get("title") or "")[:500],
        year=to_int(state.get("year")),
        season=season_value,
        episode=episode_value,
        tmdb_id=to_int(state.get("tmdb_id")),
        category=final_category,
        category_dir=category_dir,
        target_dir=target_dir,
        target_name=target_name,
        identify_stage=str(state.get("stage") or "")[:16],
        is_override=locked_ov is not None,
        reason=final_reason,
        group_key=(media_type or "unknown", group_label),
        resolution_rank=resolution_rank(state.get("screen_size") or rec_name),
        needs_confirm=needs_confirm_flag,
        is_manual_skip=False,
        is_variety_extra_excluded=bool(variety_extra_excluded_reason),
        identified_json=identified_json,
        plan_json_dict=plan_json_dict,
        dest_path=dest_path,
        state=state,
    )


def plan_prepared_entries(
    prepared: list[dict[str, Any]],
    *,
    config: OrganizePlanConfig,
    log: list[str] | None = None,
    fetch_override_details: Callable[..., Any] | None = None,
) -> list[PlannedFileDecision]:
    """纯内存规划核心（零 DB 写锁）：组级归一 → 集号/槽位分配 → 加更策略 → 目标命名。"""
    normalize_prepared_groups(prepared, log=log)

    seq_map = episode_seq.assign_sequences(
        [
            {
                "file_record_id": getattr(entry["record"], "id", None),
                "work_key": entry["work_key"],
                "episode_key": entry["episode_key"],
                "sort": entry["sort"],
                "seq": entry["seq"],
                "key": entry["key"],
            }
            for entry in prepared
        ]
    )

    used_slots: dict[tuple[str, int], set[int]] = {}
    if config.variety_episode_mode == episode_seq.VARIETY_EPISODE_MODE_SLOT:
        for e0 in prepared:
            if e0.get("media_type") != "tv":
                continue
            persisted_s = to_int(e0.get("seq"))
            if persisted_s is not None and e0.get("key") and e0.get("key") == e0.get("episode_key"):
                sn0 = to_int((e0.get("state") or {}).get("season")) or 1
                used_slots.setdefault((str(e0.get("work_key") or ""), sn0), set()).add(persisted_s)

    tmdb_index_cache: dict[int, Any] = {}
    return [
        _build_single_decision(
            entry,
            config=config,
            seq_map=seq_map,
            used_slots=used_slots,
            tmdb_index_cache=tmdb_index_cache,
            fetch_override_details=fetch_override_details,
        )
        for entry in prepared
    ]


def _prepare_single_record(
    record: Any,
    *,
    config: OrganizePlanConfig,
    locked_ov: Any,
    identify_fn: Callable[..., Any],
    fetch_override_details: Callable[..., Any] | None,
    sibling_names: list[str] | None = None,
) -> dict[str, Any]:
    rec_fid = str(getattr(record, "fid", "") or "")
    rec_name = str(getattr(record, "name", "") or "")
    parent_rel = str(getattr(record, "parent_rel", "") or "")

    if locked_ov is not None and getattr(locked_ov, "skip", False):
        return {
            "record": record,
            "payload": None,
            "state": {"stage": "manual", "title": getattr(locked_ov, "title", None) or rec_name, "reason": "人工跳过"},
            "media_type": getattr(locked_ov, "media_type", None),
            "rule_reason": "人工覆盖",
            "category": getattr(locked_ov, "category", None) or "未分类",
            "category_dir": getattr(locked_ov, "category", None) or "未分类",
            "work_key": f"skip|{rec_fid}",
            "episode_key": "",
            "sort": (0, 0, rec_name),
            "seq": None,
            "key": None,
            "override": locked_ov,
        }

    # v2.60.4: 单独排除关键词（独立于 variety_extra_policy，人工锁定覆盖 locked_ov 优先；命中直接跳过不调 TMDB/AI）
    if locked_ov is None and config.exclude_keywords:
        hit_kw = episode_seq.match_exclude_keyword(rec_name, config.exclude_keywords)
        if hit_kw:
            return {
                "record": record,
                "payload": None,
                "state": {
                    "stage": "rule",
                    "title": rec_name,
                    "reason": f"命中任务排除关键词「{hit_kw}」跳过",
                },
                "media_type": None,
                "rule_reason": "",
                "category": "未分类",
                "category_dir": "未分类",
                "work_key": f"skip|{rec_fid}",
                "episode_key": "",
                "sort": (0, 0, rec_name),
                "seq": None,
                "key": None,
                "override": None,
                "exclude_keyword_hit": hit_kw,
            }

    parent_work_title = identify.work_title_from_parent(
        parent_rel,
        extra_skip=(config.root_leaf,) if config.root_leaf else (),
    )
    effective_fallback = config.root_title or config.fallback_title
    ov_media_type = getattr(locked_ov, "media_type", None) if locked_ov is not None else None
    local_nfo_dir = ""
    if config.is_local_source and config.source_dir_path:
        local_nfo_dir = os.path.join(config.source_dir_path, parent_rel) if parent_rel else config.source_dir_path
    try:
        payload = identify_fn(
            file_name=rec_name,
            parent_dir=parent_rel,
            fallback_title=effective_fallback,
            directory_title=parent_work_title,
            path_hint=config.source_dir_path,
            media_type_hint=(ov_media_type if ov_media_type in ("movie", "tv") else config.task_media_type),
            use_tmdb=bool(config.use_tmdb),
            ai_enabled=bool(config.ai_enabled),
            sibling_names=sibling_names,
            local_nfo_dir=local_nfo_dir,
        )
    except TypeError:
        payload = identify_fn(
            file_name=rec_name,
            parent_dir=parent_rel,
            fallback_title=effective_fallback,
            directory_title=parent_work_title,
            path_hint=config.source_dir_path,
            media_type_hint=(ov_media_type if ov_media_type in ("movie", "tv") else config.task_media_type),
            use_tmdb=bool(config.use_tmdb),
            ai_enabled=bool(config.ai_enabled),
        )
    state = payload.to_payload()
    media_type = decide_media_type(state, config.task_media_type)
    details = payload.details

    if locked_ov is not None:
        if ov_media_type in ("movie", "tv"):
            media_type = ov_media_type
            state["media_type"] = media_type
        if getattr(locked_ov, "title", None):
            state["title"] = locked_ov.title
        if getattr(locked_ov, "year", None) is not None:
            state["year"] = locked_ov.year
        if getattr(locked_ov, "season", None) is not None:
            state["season"] = locked_ov.season
        if getattr(locked_ov, "episode", None) is not None:
            state["episode"] = locked_ov.episode
        if getattr(locked_ov, "tmdb_id", None) is not None:
            state["tmdb_id"] = locked_ov.tmdb_id
            if fetch_override_details is not None:
                ov_details = fetch_override_details(media_type=media_type, tmdb_id=locked_ov.tmdb_id)
                if ov_details:
                    details = ov_details
        state["stage"] = "manual"
        state["is_pack"] = False
        ov_note = getattr(locked_ov, "note", None)
        state["reason"] = f"人工校对锁定（{ov_note}）" if ov_note else "人工校对锁定"

    if locked_ov is None or not ov_media_type:
        path_type = identify.media_type_from_path(config.source_dir_path, parent_rel)
        if path_type and media_type != path_type:
            media_type = path_type

    rules = config.rules_by_type.get(media_type or "", [])
    rule = None
    rule_reason = ""
    ov_category = getattr(locked_ov, "category", None) if locked_ov is not None else None
    if ov_category:
        rule = classify.find_rule_by_name(rules, ov_category)
        rule_reason = "人工分类"
    if rule is None:
        segments = classify.path_segments(config.source_dir_path, parent_rel)
        rule = classify.match_rule_by_path(rules, segments)
        rule_reason = "路径先验" if rule is not None else ""
    if rule is None:
        rule, rule_reason = classify.match_rule(rules, details)
    if locked_ov is None and getattr(payload, "is_variety", False) and (rule is None or not (rule.match_json or "").strip("{} ")):
        variety_rule = classify.find_rule_by_name(rules, "综艺")
        if variety_rule is not None:
            rule, rule_reason = variety_rule, "综艺期数兜底"

    category = ov_category if (ov_category and rule is None) else (rule.name if rule else "未分类")
    category_dir = (rule.target or "").strip("/") if rule else category

    existing_seq, existing_key = episode_seq.read_persisted(getattr(record, "identified_json", None))
    work_key = f"{media_type or 'unknown'}|{str(state.get('title') or parent_work_title or config.root_title or '')}"
    return {
        "record": record,
        "payload": payload,
        "details": details,
        "state": state,
        "media_type": media_type,
        "rule_reason": rule_reason,
        "category": category,
        "category_dir": category_dir,
        "parent_work_title": parent_work_title,
        "work_key": work_key,
        "episode_key": episode_seq.build_episode_key(state, mode=config.variety_episode_mode),
        "sort": episode_seq.build_sort_key(state, file_name=rec_name),
        "seq": existing_seq,
        "key": existing_key,
        "override": locked_ov,
    }


@dataclass(frozen=True)
class _RecordSnapshot:
    fid: str
    name: str
    parent_rel: str
    identified_json: Any


@dataclass(frozen=True)
class _OverrideSnapshot:
    skip: bool
    media_type: Any
    title: Any
    year: Any
    season: Any
    episode: Any
    tmdb_id: Any
    category: Any
    note: Any


def _snapshot_record(record: Any) -> _RecordSnapshot:
    return _RecordSnapshot(
        fid=str(getattr(record, "fid", "") or ""),
        name=str(getattr(record, "name", "") or ""),
        parent_rel=str(getattr(record, "parent_rel", "") or ""),
        identified_json=getattr(record, "identified_json", None),
    )


def _snapshot_override(locked_ov: Any) -> _OverrideSnapshot | None:
    if locked_ov is None:
        return None
    return _OverrideSnapshot(
        skip=bool(getattr(locked_ov, "skip", False)),
        media_type=getattr(locked_ov, "media_type", None),
        title=getattr(locked_ov, "title", None),
        year=getattr(locked_ov, "year", None),
        season=getattr(locked_ov, "season", None),
        episode=getattr(locked_ov, "episode", None),
        tmdb_id=getattr(locked_ov, "tmdb_id", None),
        category=getattr(locked_ov, "category", None),
        note=getattr(locked_ov, "note", None),
    )


def scan_and_plan(
    todo: Sequence[Any],
    *,
    config: OrganizePlanConfig,
    overrides_by_fid: dict[str, Any],
    identify_fn: Callable[..., Any],
    fetch_override_details: Callable[..., Any] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    max_workers: int = 1,
) -> PlanStageResult:
    """Stage 2 入口：逐文件识别 + 分类 + 组级归一 + 集号/槽位/加更策略规划（零 DB 写锁）。"""
    stage_logs: list[str] = []
    prepared: list[dict[str, Any]] = []
    stopped = False
    todo_list = list(todo)
    total_count = len(todo_list)
    eff_workers = max(1, int(max_workers or 1))

    # 预先按父目录收集兄弟文件名样例（供 AI 兜底作为同目录上下文参考）
    siblings_by_dir: dict[str, list[str]] = {}
    for rec in todo_list:
        pr = str(getattr(rec, "parent_rel", "") or "").strip().replace("\\", "/")
        rn = str(getattr(rec, "name", "") or "").strip()
        if rn:
            bucket = siblings_by_dir.setdefault(pr.lower(), [])
            if len(bucket) < 5 and rn not in bucket:
                bucket.append(rn)

    def _emit_progress(done_cnt: int, fname: str) -> None:
        if on_progress is None:
            return
        try:
            on_progress(done_cnt, total_count, fname)
        except Exception as exc:
            logger.debug("monitor_organize on_progress callback failed: %s", exc)

    if eff_workers <= 1 or total_count <= 1:
        for idx, record in enumerate(todo_list, start=1):
            if should_stop is not None and should_stop():
                stopped = True
                stage_logs.append("收到停止请求，已中止识别阶段")
                break
            locked_ov = overrides_by_fid.get(str(getattr(record, "fid", "") or ""))
            pr_key = str(getattr(record, "parent_rel", "") or "").strip().replace("\\", "/").lower()
            prepared.append(
                _prepare_single_record(
                    record,
                    config=config,
                    locked_ov=locked_ov,
                    identify_fn=identify_fn,
                    fetch_override_details=fetch_override_details,
                    sibling_names=siblings_by_dir.get(pr_key),
                )
            )
            _emit_progress(idx, str(getattr(record, "name", "") or ""))
    else:
        # 在主线程物化纯 Python 快照，严禁工作线程触碰主线程 ORM 惰性加载
        work_items: list[tuple[int, Any, Any, _RecordSnapshot, _OverrideSnapshot | None, list[str] | None]] = []
        for idx, record in enumerate(todo_list):
            rec_snap = _snapshot_record(record)
            locked_ov = overrides_by_fid.get(rec_snap.fid)
            ov_snap = _snapshot_override(locked_ov)
            pr_key = rec_snap.parent_rel.strip().replace("\\", "/").lower()
            work_items.append((idx, record, locked_ov, rec_snap, ov_snap, siblings_by_dir.get(pr_key)))

        results_by_idx: dict[int, dict[str, Any]] = {}
        done_count = 0
        next_submit = 0
        max_in_flight = min(total_count, max(eff_workers * 2, eff_workers))
        in_flight: dict[Future[dict[str, Any]], tuple[int, Any, Any, str]] = {}

        with ThreadPoolExecutor(max_workers=min(eff_workers, total_count), thread_name_prefix="mon_id") as pool:
            while next_submit < total_count or in_flight:
                if not stopped and should_stop is not None and should_stop():
                    stopped = True
                    stage_logs.append("收到停止请求，已中止识别阶段")
                    for fut in list(in_flight):
                        fut.cancel()

                while not stopped and next_submit < total_count and len(in_flight) < max_in_flight:
                    idx, orig_rec, orig_ov, rec_snap, ov_snap, sibs = work_items[next_submit]
                    next_submit += 1
                    fut = pool.submit(
                        _prepare_single_record,
                        rec_snap,
                        config=config,
                        locked_ov=ov_snap,
                        identify_fn=identify_fn,
                        fetch_override_details=fetch_override_details,
                        sibling_names=sibs,
                    )
                    in_flight[fut] = (idx, orig_rec, orig_ov, rec_snap.name)

                if not in_flight:
                    break

                done_futs, _ = futures_wait(list(in_flight.keys()), timeout=0.25, return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    idx, orig_rec, orig_ov, rec_name = in_flight.pop(fut)
                    if fut.cancelled():
                        continue
                    entry = fut.result()
                    entry["record"] = orig_rec
                    entry["override"] = orig_ov
                    results_by_idx[idx] = entry
                    done_count += 1
                    _emit_progress(done_count, rec_name)

        # 严格按原始 todo 索引顺序还原，确保后续分组与集号分配 100% 确定性
        prepared = [results_by_idx[i] for i in sorted(results_by_idx)]

    decisions = plan_prepared_entries(
        prepared,
        config=config,
        log=stage_logs,
        fetch_override_details=fetch_override_details,
    )
    return PlanStageResult(decisions=decisions, stopped=stopped, logs=stage_logs)
