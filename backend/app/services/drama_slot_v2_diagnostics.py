"""Wave 5-2C (Dot 工单 B): Wave 2B 老任务槽位冲突只读诊断与差异预览。

严格边界（v3.5.0 铁律）：
1. 100% 只读：严禁写 v2 索引、严禁切流、严禁推高进度、严禁删除网盘/本地文件、严禁触发媒体库刷新；
2. 每条冲突列出具体证据：旧槽（old_slot）、拟议新槽（proposed_new_slot）、来源文件（source_files）与冲突原因；
   同 FID 对应多文件或多集数记录时全部列出并标明「同 FID 不等于同内容，严禁静默合并」；
   历史异常编号（如 901/1058）原样保留，不直接删或强修；
3. 快照不完整护栏：云盘掉线/分页未扫完/返回空响应，或媒体库不可用/空响应时，
   显式标为「证据不完整/不能判断」（judgment_status="evidence_incomplete"），绝不解释为删除或空库。
"""

from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import logging
import posixpath
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.services.canonical_episode_slot import anchored
from app.services.drama_progress_index import extract_progress_entry_from_file
from app.services.drama_slot_v2_entries import SlotBuilder, task_identity
from app.services.drama_slot_v2_evidence import exact_files
from app.services.drama_slot_v2_store import Conflict, Legacy, Slot, State

logger = logging.getLogger(__name__)

SHARED_CODE = "SHARED_FID_POLLUTION"
STITCHED_CODE = "STITCHED_QUALITY_FID_MISMATCH"
AMBIGUOUS_CODE = "AMBIGUOUS_ORDINAL_OR_S00_COLLISION"
UNANCHORED_CODE = "UNANCHORED_PATH_OR_NULL_FID"
ORPHAN_CODE = "ORPHAN_TASK_ROW"
LEGACY_DIRTY_CODE = "LEGACY_DIRTY_ORDINAL"

_COMPLETE_STATES = frozenset({"complete", "ok", "healthy"})

_DRIVE_INCOMPLETE_LABELS = {
    "offline": "云盘当前掉线或不可连接，无法核实目录真实文件，严禁按删除或空库处理",
    "partial_pagination": "云盘目录分页未扫描完整，快照证据不全，暂不能判断槽位差异",
    "empty_response": "云盘目录返回空响应，无法确认文件是否缺失，严禁当作空库或已删除",
    "error": "读取云盘目录发生异常，当前证据不完整，暂不能判断",
    "unknown": "云盘快照状态未知，暂不能判断槽位归属",
}

_LIBRARY_INCOMPLETE_LABELS = {
    "offline": "媒体库当前掉线，无法核对已入库剧集，严禁当作空库处理",
    "unavailable": "媒体库暂不可用，无法核对已入库剧集，暂不能判断",
    "empty_response": "媒体库返回空响应，无法确认入库状态，严禁当作空库或删除处理",
    "error": "查询媒体库发生异常，当前证据不完整，暂不能判断",
    "unknown": "媒体库快照状态未知，暂不能判断",
}


def _format_fid(fid: str | None, *, redact_fid: bool) -> str | None:
    raw = str(fid or "").strip()
    if not raw:
        return None
    if not redact_fid:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"fid#{digest}"


_MAX_MONTH_DAYS = (0, 31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_RE_EXPLICIT_EPISODE_SYNTAX = re.compile(
    r"(?:(?<![A-Za-z0-9])S0*\d{1,2}\s*E0*\d{1,4}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])EP(?:ISODE)?\s*0*\d{1,4}(?![A-Za-z0-9])"
    r"|第\s*0*\d{1,4}\s*[集话話])",
    re.IGNORECASE,
)
_OFFLINE_RUNTIME_STATUSES = frozenset({"offline", "error", "expired", "invalid", "reauth_required", "disabled"})


def _is_calendar_mmdd_number(ep: int) -> bool:
    if not (101 <= ep <= 1231):
        return False
    month, day = divmod(ep, 100)
    return 1 <= month <= 12 and 1 <= day <= _MAX_MONTH_DAYS[month]


def _has_explicit_episode_syntax(source_names: list[str] | tuple[str, ...]) -> bool:
    return any(_RE_EXPLICIT_EPISODE_SYNTAX.search(str(n or "")) for n in (source_names or ()))


def _is_abnormal_legacy_episode(
    season: int,
    episode: int,
    *,
    source_names: list[str] | tuple[str, ...] = (),
) -> bool:
    # 放行合法 S00 特典（season == 0）；仅 season < 0 或 episode <= 0 必为异常
    if season < 0 or episode <= 0:
        return True
    # 若来源文件名本身带有明确 SxxExx / EPxxx / 第X集 语法（如柯南 S01E105 / S01E1120），绝不误判为脏期号
    if _has_explicit_episode_syntax(source_names):
        return False
    if _is_calendar_mmdd_number(episode):
        return True
    return episode >= 900


def _serialize_legacy_slot(
    row: Legacy | None,
    detail: dict[str, Any],
    *,
    redact_fid: bool,
    source_names: list[str] | tuple[str, ...] = (),
) -> dict[str, Any] | None:
    if row is not None:
        return {
            "v1_row_id": int(row.id),
            "account_id": row.account_id,
            "season": int(row.season),
            "episode": int(row.episode),
            "content_variant": str(row.content_variant or "main"),
            "quality_rank": int(row.quality_rank or 1),
            "file_size": int(row.file_size) if row.file_size is not None else None,
            "fid_ref": _format_fid(row.fid, redact_fid=redact_fid),
            "is_abnormal_number": _is_abnormal_legacy_episode(
                int(row.season), int(row.episode), source_names=source_names,
            ),
        }
    if not detail:
        return None
    season = detail.get("season")
    episode = detail.get("episode")
    return {
        "v1_row_id": None,
        "account_id": detail.get("account_id"),
        "season": int(season) if season is not None else None,
        "episode": int(episode) if episode is not None else None,
        "content_variant": str(detail.get("content_variant") or "main"),
        "quality_rank": int(detail.get("quality_rank") or 1),
        "file_size": None,
        "fid_ref": None,
        "is_abnormal_number": (
            _is_abnormal_legacy_episode(int(season), int(episode), source_names=source_names)
            if season is not None and episode is not None
            else False
        ),
    }


def _serialize_source_file(file_row: Cache, *, redact_fid: bool) -> dict[str, Any]:
    parent = posixpath.dirname(str(file_row.full_path or ""))
    parsed = extract_progress_entry_from_file(filename=str(file_row.name or ""), full_path=parent)
    return {
        "cache_id": int(file_row.id),
        "account_id": int(file_row.account_id),
        "fid_ref": _format_fid(file_row.fid, redact_fid=redact_fid),
        "name": str(file_row.name or ""),
        "full_path": str(file_row.full_path or ""),
        "size": int(file_row.size) if file_row.size is not None else None,
        "parsed_season": int(parsed["season"]) if parsed and parsed.get("season") is not None else None,
        "parsed_episode": int(parsed["episode"]) if parsed and parsed.get("episode") is not None else None,
        "parsed_episode_end": int(parsed["episode_end"]) if parsed and parsed.get("episode_end") is not None else None,
        "parsed_period_raw": parsed.get("period_raw") if parsed else None,
    }


def _assess_snapshot_completeness(
    db: Session,
    *,
    account_ids: set[int],
    drive_snapshot_state: str,
    library_snapshot_state: str,
    snapshot_incomplete_reasons: list[str] | None,
) -> tuple[bool, list[str]]:
    from app.services.drive_account_lsdir_static_state import load_scan_state_readonly

    reasons: list[str] = []
    drv_state = str(drive_snapshot_state or "complete").strip().lower()
    lib_state = str(library_snapshot_state or "complete").strip().lower()
    if drv_state not in _COMPLETE_STATES:
        reasons.append(_DRIVE_INCOMPLETE_LABELS.get(drv_state, _DRIVE_INCOMPLETE_LABELS["unknown"]))
    if lib_state not in _COMPLETE_STATES:
        reasons.append(_LIBRARY_INCOMPLETE_LABELS.get(lib_state, _LIBRARY_INCOMPLETE_LABELS["unknown"]))
    if account_ids:
        accounts = db.scalars(
            select(DriveAccount).where(DriveAccount.id.in_(sorted(account_ids))).order_by(DriveAccount.id)
        ).all()
        for acc in accounts:
            acc_name = str(acc.name or f"#{acc.id}")
            if not bool(acc.enabled):
                reasons.append(f"关联网盘账号「{acc_name}」当前未启用，证据不完整，不能判断")
                continue
            rt_status = str(getattr(acc, "runtime_status", "") or "").strip().lower()
            if rt_status in _OFFLINE_RUNTIME_STATUSES:
                reasons.append(f"关联网盘账号「{acc_name}」运行态异常（{rt_status}），证据不完整，不能判断")
                continue
            has_cache = db.execute(
                select(Cache.id).where(Cache.account_id == int(acc.id)).limit(1)
            ).first() is not None
            # Historical diagnostics can describe cached differences even without
            # a scan journal. Only the cutover verifier may authorize a switch.
            scans = [load_scan_state_readonly(acc.id, acc.drive_type, static=k) for k in (False, True)]
            if any(s and (s.get("status") != "completed" or s.get("last_error")
                          or s.get("checkpoint") is not None) for s in scans):
                reasons.append(f"关联网盘账号「{acc_name}」目录扫描未完成，证据不完整，不能判断")
            elif not has_cache and not any(scans):
                reasons.append(f"关联网盘账号「{acc_name}」目录缓存为空且无有效扫盘完成记录，证据不完整，不能判断")
    for extra_reason in (snapshot_incomplete_reasons or []):
        text = str(extra_reason or "").strip()
        if text and text not in reasons:
            reasons.append(text)
    return len(reasons) == 0, reasons


def _distinct_v2_peers(legacy_peers: list[Legacy], v2_peers: list[Slot]) -> list[Slot]:
    """过滤掉由 backfill 镜像产生的同槽 v2 行，仅保留真正与 v1 冲突的跨表同 FID 记录。"""
    if not v2_peers:
        return []
    legacy_sigs = {
        (int(p.season), int(p.episode), str(p.content_variant or "main"))
        for p in legacy_peers
    }
    out: list[Slot] = []
    for s in v2_peers:
        if str(getattr(s, "source_kind", "") or "").strip().lower() == "backfill":
            # A failed MMDD mapping retains the source token instead of an episode.
            token = s.period_raw if not s.episode and (s.period_raw or "").isdigit() else None
            sig = (int(s.season), int(s.episode or token or 0), str(s.content_variant or "main"))
            if sig in legacy_sigs:
                continue
        out.append(s)
    return out


def _propose_new_slot_readonly(
    builder: SlotBuilder | None,
    legacy_row: Legacy | None,
    source_files: list[Cache],
    peer_rows: list[Legacy],
    v2_peers: list[Slot],
    *,
    can_judge: bool,
    conflict_category: str,
) -> dict[str, Any] | None:
    """纯内存只读推演拟议新槽；存在多义、缺证或快照不全时返回 None，绝不强猜或写库。"""
    distinct_v2 = _distinct_v2_peers(peer_rows, v2_peers)
    if not can_judge or builder is None or legacy_row is None:
        return None
    if conflict_category in ("shared_fid_ambiguity", "missing_evidence", "orphan_record", "evidence_incomplete"):
        return None
    if len(source_files) != 1 or (len(peer_rows) + len(distinct_v2)) > 1:
        return None
    file_row = source_files[0]
    parent = posixpath.dirname(str(file_row.full_path or ""))
    parsed = extract_progress_entry_from_file(filename=str(file_row.name or ""), full_path=parent)
    if not parsed or parsed.get("episode") is None:
        return None
    season = int(parsed.get("season") if parsed.get("season") is not None else legacy_row.season)
    episode = int(parsed["episode"])
    episode_end = int(parsed.get("episode_end") or episode)
    if _is_abnormal_legacy_episode(season, episode, source_names=[str(file_row.name or "")]):
        return None
    raw = {
        "season": season,
        "episode": episode,
        "episode_end": episode_end,
        "content_variant": str(legacy_row.content_variant or "main"),
        "quality_rank": int(legacy_row.quality_rank or 1),
        "file_size": int(file_row.size) if file_row.size is not None else legacy_row.file_size,
        "fid": legacy_row.fid,
        "full_path": str(file_row.full_path or ""),
        "part": parsed.get("part"),
        "edition": parsed.get("edition"),
        "period_raw": parsed.get("period_raw"),
    }
    try:
        built = builder.build(raw, legacy_row.account_id, legacy_id=legacy_row.id)
    except (ValueError, TypeError) as exc:
        logger.debug("readonly slot preview skipped legacy_id=%s (%s)", legacy_row.id, type(exc).__name__)
        return None
    if built.get("verification_state") != "verified" or not built.get("episode"):
        return None
    return {
        "season": int(built["season"]),
        "episode": int(built["episode"]),
        "episode_end": int(built["episode_end"] or built["episode"]),
        "content_variant": str(built.get("content_variant") or "main"),
        "quality_rank": int(built.get("quality_rank") or 1),
        "full_path": str(built.get("full_path") or ""),
        "verification_state": "preview_candidate_only",
        "applied": False,
    }


def _classify_conflict_item(
    conflict_code: str,
    legacy_row: Legacy | None,
    source_files: list[Cache],
    peer_rows: list[Legacy],
    v2_peers: list[Slot],
    *,
    can_judge: bool,
) -> tuple[str, str]:
    distinct_v2 = _distinct_v2_peers(peer_rows, v2_peers)
    total_records = len(peer_rows) + len(distinct_v2)
    if not can_judge:
        return "evidence_incomplete", "云盘或媒体库快照不完整，证据不完整/不能判断，已原样保留不删不改"
    if conflict_code == ORPHAN_CODE:
        return "orphan_record", "原任务记录已不存在，历史进度记录仅作只读展示，不自动删除"
    if conflict_code == SHARED_CODE or len(source_files) > 1 or total_records > 1:
        return (
            "shared_fid_ambiguity",
            f"同一文件标识关联 {max(total_records, 1)} 条记录与 {len(source_files)} 个缓存文件，"
            "同 FID 不等于同内容，严禁静默合并",
        )
    if conflict_code == UNANCHORED_CODE:
        return "missing_evidence", "旧记录缺少有效网盘文件标识或对应账号信息，证据不足，无法自动定位新槽位"
    if conflict_code == STITCHED_CODE:
        return "stitched_quality_mismatch", "缓存文件的体积或画质与旧索引记录不一致，仅展示差异预览，未改动原记录"
    if conflict_code in (AMBIGUOUS_CODE, LEGACY_DIRTY_CODE):
        ep_desc = f"第 {legacy_row.season} 季第 {legacy_row.episode} 集" if legacy_row is not None else "异常集号"
        return (
            "legacy_dirty_data",
            f"历史记录存在异常或歧义编号（{ep_desc}），缺少可靠映射依据，已原样保留不直接删除或强修",
        )
    if not source_files:
        return "missing_evidence", "目录缓存中未找到对应来源文件，证据不足，暂不推断新槽位"
    return "legacy_dirty_data", "历史槽位存在待核对差异，仅只读预览未执行切换"


def _load_readonly_evidence(
    db: Session, task_id: int
) -> tuple[
    list[Conflict],
    list[Legacy],
    list[Slot],
    dict[tuple[int | None, str], list[Cache]],
    dict[tuple[int | None, str], list[Legacy]],
    dict[tuple[int | None, str], list[Slot]],
]:
    conflicts = list(
        db.scalars(
            select(Conflict).where(Conflict.task_id == task_id, Conflict.resolved.is_(False)).order_by(Conflict.id)
        ).all()
    )
    legacy_rows = list(db.scalars(select(Legacy).where(Legacy.task_id == task_id).order_by(Legacy.id)).all())
    v2_rows = list(db.scalars(select(Slot).where(Slot.task_id == task_id).order_by(Slot.id)).all())

    fid_keys: set[tuple[int, str]] = set()
    legacy_by_key: dict[tuple[int | None, str], list[Legacy]] = defaultdict(list)
    v2_by_key: dict[tuple[int | None, str], list[Slot]] = defaultdict(list)
    for row in legacy_rows:
        if row.fid:
            legacy_by_key[(row.account_id, str(row.fid))].append(row)
        if anchored(row.account_id, row.fid):
            fid_keys.add((int(row.account_id), str(row.fid)))
    for v2 in v2_rows:
        if v2.fid:
            v2_by_key[(v2.account_id, str(v2.fid))].append(v2)
        if anchored(v2.account_id, v2.fid):
            fid_keys.add((int(v2.account_id), str(v2.fid)))
    for c in conflicts:
        if anchored(c.account_id, c.fid):
            fid_keys.add((int(c.account_id), str(c.fid)))

    cache_by_key: dict[tuple[int | None, str], list[Cache]] = defaultdict(list)
    if fid_keys:
        for f in exact_files(db, fid_keys):
            cache_by_key[(int(f.account_id), str(f.fid))].append(f)
    return conflicts, legacy_rows, v2_rows, cache_by_key, legacy_by_key, v2_by_key


def _build_diagnostic_entry(
    *,
    conflict_id: int | None,
    conflict_code: str,
    legacy_row: Legacy | None,
    detail: dict[str, Any],
    cache_by_key: dict[tuple[int | None, str], list[Cache]],
    legacy_by_key: dict[tuple[int | None, str], list[Legacy]],
    v2_by_key: dict[tuple[int | None, str], list[Slot]],
    builder: SlotBuilder | None,
    can_judge: bool,
    redact_fid: bool,
) -> dict[str, Any]:
    acc_id = legacy_row.account_id if legacy_row is not None else detail.get("account_id")
    fid = legacy_row.fid if legacy_row is not None else detail.get("fid")
    key = (acc_id, str(fid)) if fid else None
    source_files = list(cache_by_key.get(key, [])) if key is not None else []
    source_names = [str(f.name or "") for f in source_files]
    peer_rows = list(legacy_by_key.get(key, [])) if key is not None else []
    v2_peers = _distinct_v2_peers(peer_rows, list(v2_by_key.get(key, [])) if key is not None else [])
    category, reason_summary = _classify_conflict_item(
        conflict_code, legacy_row, source_files, peer_rows, v2_peers, can_judge=can_judge
    )
    proposed = _propose_new_slot_readonly(
        builder, legacy_row, source_files, peer_rows, v2_peers, can_judge=can_judge, conflict_category=category
    )
    peer_summaries = [
        {
            "table": "v1",
            "v1_row_id": int(p.id),
            "season": int(p.season),
            "episode": int(p.episode),
            "content_variant": str(p.content_variant or "main"),
            "quality_rank": int(p.quality_rank or 1),
        }
        for p in peer_rows
    ] + [
        {
            "table": "v2",
            "slot_id": int(s.id),
            "season": int(s.season),
            "episode": int(s.episode) if s.episode is not None else None,
            "content_variant": str(s.content_variant or "main"),
            "quality_rank": int(s.quality_rank or 1),
        }
        for s in v2_peers
    ]
    return {
        "conflict_id": conflict_id,
        "conflict_code": conflict_code,
        "conflict_category": category,
        "old_slot": _serialize_legacy_slot(legacy_row, detail, redact_fid=redact_fid, source_names=source_names),
        "proposed_new_slot": proposed,
        "source_files": [_serialize_source_file(f, redact_fid=redact_fid) for f in source_files],
        "shared_fid_peers": peer_summaries if len(peer_summaries) > 1 or len(source_files) > 1 else [],
        "shared_fid_merged": False,
        "reason_summary": reason_summary,
        "action_taken": "readonly_preview_only",
    }


def diagnose_task_slot_conflicts_readonly(
    db: Session,
    task_id: int,
    *,
    drive_snapshot_state: str = "complete",
    library_snapshot_state: str = "complete",
    snapshot_incomplete_reasons: list[str] | None = None,
    redact_fid: bool = False,
) -> dict[str, Any]:
    """对老任务 Wave 2B 冲突生成 100% 只读诊断与差异预览，严禁任何写库/切流/删文件/刷新动作。"""
    task = task_identity(db, task_id)
    state_status = db.scalar(select(State.status).where(State.task_id == task_id)) or "unmigrated"
    conflicts, legacy_rows, v2_rows, cache_by_key, legacy_by_key, v2_by_key = _load_readonly_evidence(db, task_id)
    legacy_by_id = {int(r.id): r for r in legacy_rows}

    referenced_accounts = {
        int(a)
        for a in [*(r.account_id for r in legacy_rows), *(v.account_id for v in v2_rows), *(c.account_id for c in conflicts)]
        if a is not None and int(a) > 0
    }
    can_judge, incomplete_reasons = _assess_snapshot_completeness(
        db,
        account_ids=referenced_accounts,
        drive_snapshot_state=drive_snapshot_state,
        library_snapshot_state=library_snapshot_state,
        snapshot_incomplete_reasons=snapshot_incomplete_reasons,
    )
    builder = SlotBuilder(db, task) if task is not None else None

    items: list[dict[str, Any]] = []
    covered_v1_ids: set[int] = set()
    for c in conflicts:
        detail = json.loads(c.detail_json) if c.detail_json else {}
        detail = dict(detail)
        detail.setdefault("account_id", c.account_id)
        detail.setdefault("fid", c.fid)
        v1_row = legacy_by_id.get(int(c.v1_row_id)) if c.v1_row_id is not None else None
        if v1_row is not None:
            covered_v1_ids.add(int(v1_row.id))
        items.append(
            _build_diagnostic_entry(
                conflict_id=int(c.id),
                conflict_code=str(c.conflict_code),
                legacy_row=v1_row,
                detail=detail,
                cache_by_key=cache_by_key,
                legacy_by_key=legacy_by_key,
                v2_by_key=v2_by_key,
                builder=builder,
                can_judge=can_judge,
                redact_fid=redact_fid,
            )
        )

    # 同步检查尚未回填/未落冲突账本的历史异常脏数据、缺证行与同 FID 多义行（含 v1/v2 跨表冲突；仅只读预览不写库）
    for row in legacy_rows:
        if int(row.id) in covered_v1_ids:
            continue
        key = (row.account_id, str(row.fid)) if row.fid else None
        files = cache_by_key.get(key, []) if key is not None else []
        source_names = [str(f.name or "") for f in files]
        peers = legacy_by_key.get(key, []) if key is not None else []
        v2_peers = _distinct_v2_peers(peers, v2_by_key.get(key, []) if key is not None else [])
        extra_code = ""
        if not anchored(row.account_id, row.fid):
            extra_code = UNANCHORED_CODE
        elif (len(peers) + len(v2_peers)) > 1 or len(files) > 1:
            extra_code = SHARED_CODE
        elif _is_abnormal_legacy_episode(int(row.season), int(row.episode), source_names=source_names):
            extra_code = LEGACY_DIRTY_CODE
        elif not files and can_judge:
            extra_code = UNANCHORED_CODE
        if extra_code:
            items.append(
                _build_diagnostic_entry(
                    conflict_id=None,
                    conflict_code=extra_code,
                    legacy_row=row,
                    detail={},
                    cache_by_key=cache_by_key,
                    legacy_by_key=legacy_by_key,
                    v2_by_key=v2_by_key,
                    builder=builder,
                    can_judge=can_judge,
                    redact_fid=redact_fid,
                )
            )

    category_counts: dict[str, int] = defaultdict(int)
    for item in items:
        category_counts[str(item["conflict_category"])] += 1

    abnormal_episodes = sorted({
        int(r.episode)
        for r in legacy_rows
        if _is_abnormal_legacy_episode(
            int(r.season),
            int(r.episode),
            source_names=[str(f.name or "") for f in (cache_by_key.get((r.account_id, str(r.fid)), []) if r.fid else [])],
        )
    })
    shared_fid_groups = []
    all_fid_keys = sorted(set(legacy_by_key.keys()) | set(v2_by_key.keys()), key=lambda kv: (kv[0] or 0, kv[1]))
    for acc_id, fid in all_fid_keys:
        peers = legacy_by_key.get((acc_id, fid), [])
        v2_peers = _distinct_v2_peers(peers, v2_by_key.get((acc_id, fid), []))
        files = cache_by_key.get((acc_id, fid), [])
        if (len(peers) + len(v2_peers)) > 1 or len(files) > 1:
            shared_fid_groups.append(
                {
                    "account_id": acc_id,
                    "fid_ref": _format_fid(fid, redact_fid=redact_fid),
                    "legacy_rows": [
                        {"v1_row_id": int(p.id), "season": int(p.season), "episode": int(p.episode), "content_variant": str(p.content_variant or "main")}
                        for p in peers
                    ],
                    "v2_rows": [
                        {"slot_id": int(s.id), "season": int(s.season), "episode": int(s.episode) if s.episode is not None else None, "content_variant": str(s.content_variant or "main")}
                        for s in v2_peers
                    ],
                    "source_files": [_serialize_source_file(f, redact_fid=redact_fid) for f in files],
                    "merged": False,
                    "note": "同 FID 不等于同内容，已完整列出全部关联记录与文件，严禁静默合并",
                }
            )

    if not can_judge:
        judgment_status = "evidence_incomplete"
        judgment_label = "证据不完整/不能判断"
    elif items:
        judgment_status = "has_conflicts"
        judgment_label = "发现老任务槽位冲突（仅只读预览，未切流、未改旧索引）"
    else:
        judgment_status = "ready_for_preview"
        judgment_label = "未发现槽位冲突（仅只读预览，未执行切流）"

    return {
        "task_id": int(task_id),
        "backfill_status": str(state_status),
        "readonly": True,
        "cutover_performed": False,
        "v2_written": 0,
        "progress_advanced": False,
        "files_deleted": 0,
        "library_refresh_triggered": False,
        "can_judge": can_judge,
        "judgment_status": judgment_status,
        "judgment_label": judgment_label,
        "treat_as_empty_library": False,
        "treat_as_deleted": False,
        "incomplete_reasons": incomplete_reasons,
        "summary": {
            "total_legacy_rows": len(legacy_rows),
            "total_v2_rows": len(v2_rows),
            "unresolved_conflict_count": len(conflicts),
            "diagnostic_item_count": len(items),
            "category_counts": dict(category_counts),
            "legacy_abnormal_episodes": abnormal_episodes,
            "legacy_abnormal_preserved_untouched": True,
            "shared_fid_group_count": len(shared_fid_groups),
        },
        "shared_fid_groups": shared_fid_groups,
        "items": items,
    }


__all__ = [
    "LEGACY_DIRTY_CODE",
    "diagnose_task_slot_conflicts_readonly",
]
