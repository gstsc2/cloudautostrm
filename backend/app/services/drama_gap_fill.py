"""115 单集漏集补全。按任务、季、集持久化槽位锁，先核对待验证转存，再按预算搜源。"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any, Callable, Iterable, Mapping, Sequence
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.models.task import Task
from app.services.drama_gap_fill_policy import (
    CONFIRMED_LIBRARY_SOURCE_KINDS,
    CandidateValidationResult,
    CloudReconcileResult,
    DEFAULT_SEARCH_BACKOFF_MINUTES,
    DEFAULT_SEARCH_BUDGET_PER_RUN,
    DispatchAcquireResult,
    GAP_FILL_CONFIG_KEY,
    GAP_FILL_STATE_KEY,
    GapCandidate,
    GapFillEligibility,
    MAX_SCANNED_PACKAGE_FPS,
    STATE_CONFIRMED,
    STATE_DISPATCHED_PENDING_VERIFY,
    STATE_LABELS_ZH,
    STATE_WAITING_QUALITY,
    STATE_WAITING_SEARCH,
    VALID_SLOT_STATES,
    _atomic_update_task_extra,
    _count_tmdb_regular_seasons,
    _ensure_utc,
    _load_tmdb_details_for_task,
    _normalize_gap_state,
    _parse_extra_dict,
    _parse_utc_iso,
    _positive_int,
    _prune_gap_slots,
    _resolve_gap_quality_target,
    _to_utc_iso,
    candidate_package_fingerprint,
    compute_gap_wait_deadline,
    default_gap_fill_config,
    evaluate_confirmed_slot_upgrade_handoff,
    evaluate_task_gap_fill_eligibility,
    make_slot_key,
    normalize_gap_fill_config,
    resolve_confirmed_library_episodes,
    resolve_expected_aired_in_scope,
    set_task_gap_fill_config,
    validate_gap_candidate, excluded_gap_content, blocked_slots,
    _collect_valid_candidates_within_budget, _pick_stored_best_candidate,
)
from app.services.drama_quality_policy import MediaQualityInfo, parse_media_quality, resolve_local_timezone

from app.services._parts_b7_fix2.binding import manual_locked

logger = logging.getLogger(__name__)
PENDING_ABSENT_RECONCILE_GRACE_SECONDS = 60


def _require_task_id(task: Task) -> int:
    tid = _positive_int(getattr(task, "id", None))
    if tid is None:
        raise ValueError("任务缺少有效的持久化 task.id")
    return tid


def _load_fresh_extra(db: Session, task: Task) -> dict[str, Any]:
    tid = _positive_int(getattr(task, "id", None))
    if tid is not None:
        raw = db.scalar(select(Task.extra_json).where(Task.id == tid))
        if raw is not None:
            return _parse_extra_dict(raw)
    return _parse_extra_dict(getattr(task, "extra_json", None))


from app.services.drama_gap_fill_runtime import (  # noqa: E402
    _enqueue_wash_handoff_in_extra,
    _release_non_115_stale_slots,
    compensate_gap_slot_ingest,
    dispatch_115_gap_transfer,
    inspect_task_episode_gaps,
    inspect_tasks_gap_summary,
    mark_wash_handoff_consumed,
    probe_115_slot_cloud_presence,
    run_scheduled_115_gap_fill_tasks,
    search_115_single_episode_candidates,
)


def _candidate_dict(cand: GapCandidate, quality: MediaQualityInfo | None, *, now_iso: str) -> dict[str, Any]:
    return {
        "url": str(cand.url or "").strip(),
        "file_name": str(cand.file_name or "").strip(),
        "fid": str(cand.fid or "").strip(),
        "file_size": int(cand.file_size) if cand.file_size is not None else None,
        "parent_dir": str(cand.parent_dir or "").strip(),
        "share_title": str(cand.share_title or "").strip(),
        "passcode": str(cand.passcode or "").strip(),
        "quality_rank": int(quality.rank) if quality is not None else 1,
        "quality_label": str(quality.label) if quality is not None else "unknown",
        "hdr_tag": str(quality.hdr_tag) if quality is not None else "sdr",
        "seen_at": now_iso,
    }


def _candidate_rank_tuple(entry: Mapping[str, Any] | None) -> tuple[int, int]:
    if not isinstance(entry, Mapping):
        return (0, 0)
    return (int(entry.get("quality_rank") or 0), int(entry.get("file_size") or 0))


def _new_slot_entry(task_id: int, season: int, episode: int, *, state: str, now_iso: str) -> dict[str, Any]:
    return {
        "task_id": int(task_id),
        "season": int(season),
        "episode": int(episode),
        "slot_key": make_slot_key(season, episode),
        "state": state,
        "substate": "",
        "attempts_used": 0,
        "total_attempts": 0,
        "no_candidate_streak": 0,
        "last_search_at": None,
        "next_retry_at": None,
        "scanned_package_fingerprints": [],
        "first_seen_at": None,
        "wait_deadline_at": None,
        "best_candidate": None,
        "dispatch_id": "",
        "dispatch_owner": "",
        "dispatched_at": None,
        "dispatched_shareurl": "",
        "dispatched_file_name": "",
        "dispatched_quality_rank": 1,
        "dispatched_quality_label": "unknown",
        "quality_fallback": False,
        "receipt_status": "",
        "cloud_file_present": False,
        "cloud_fid": "",
        "cloud_file_name": "",
        "cloud_full_path": "",
        "cloud_file_size": None,
        "media_library_confirmed": False,
        "ingest_compensation_count": 0,
        "last_ingest_compensation_at": None,
        "deferred_upgrade_candidate": None,
        "upgrade_handoff_status": "",
        "upgrade_handoff_reason": "",
        "confirmed_at": None,
        "last_reason": "",
        "updated_at": now_iso,
    }


def try_acquire_dispatch_slot(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    source: str,
    candidate: GapCandidate | None = None,
    quality_rank: int = 1,
    quality_label: str = "unknown",
    quality_fallback: bool = False,
    now_utc: datetime | None = None,
    commit: bool = True,
) -> DispatchAcquireResult:
    """以数据库持久槽位 `(task_id, season, episode)` 原子抢占唯一派发权（防常规追更与补漏撞车）。"""
    slot_key = make_slot_key(season, episode)
    now_iso = _to_utc_iso(_ensure_utc(now_utc))
    owner = str(source or "gap_fill").strip() or "gap_fill"
    new_dispatch_id = f"{owner}-{uuid.uuid4().hex[:12]}"

    def _mutate(extra: dict[str, Any]) -> tuple[bool, DispatchAcquireResult]:
        if owner == "gap_fill" and (blocked_slots(extra, {(season, episode)})
                                   or (candidate and excluded_gap_content(candidate))):
            return False, DispatchAcquireResult(False, STATE_WAITING_SEARCH, slot_key, "", owner, "当前槽位不允许补集")
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        slots = state_doc["slots"]
        cur = slots.get(slot_key) or _new_slot_entry(task_id, season, episode, state=STATE_WAITING_SEARCH, now_iso=now_iso)
        cur_state = str(cur.get("state") or STATE_WAITING_SEARCH)

        if cur_state == STATE_DISPATCHED_PENDING_VERIFY:
            deferred_recorded = False
            if candidate is not None:
                qinfo = parse_media_quality(candidate.file_name, file_size=candidate.file_size, parent_path=candidate.parent_dir or None)
                eff_rank = int(qinfo.rank) if str(candidate.file_name or "").strip() and qinfo.label != "unknown" else int(quality_rank or 1)
                if eff_rank > int(cur.get("dispatched_quality_rank") or 1):
                    cand_obj = _candidate_dict(candidate, qinfo, now_iso=now_iso)
                    cand_obj["quality_rank"] = eff_rank
                    cand_obj["quality_label"] = str(qinfo.label if qinfo.label != "unknown" else (quality_label or "unknown"))
                    if _candidate_rank_tuple(cand_obj) > _candidate_rank_tuple(cur.get("deferred_upgrade_candidate")):
                        cur["deferred_upgrade_candidate"] = cand_obj
                        if str(cur.get("receipt_status") or "") in ("", "pending", "transferred", "reconciled_cloud_present"):
                            cur["substate"] = "awaiting_library_before_upgrade"
                            cur["last_reason"] = f"已转存待媒体库入库确认，暂存 {cand_obj['quality_label']} 候选待确认后交独立洗版队列"
                        cur["updated_at"] = now_iso
                        slots[slot_key] = cur
                        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
                        deferred_recorded = True
            return deferred_recorded, DispatchAcquireResult(
                acquired=False,
                state=STATE_DISPATCHED_PENDING_VERIFY,
                slot_key=slot_key,
                dispatch_id=str(cur.get("dispatch_id") or ""),
                owner=str(cur.get("dispatch_owner") or ""),
                reason="该集已派发待确认，禁止并发二次转存",
                deferred_upgrade_recorded=deferred_recorded,
            )

        if cur_state == STATE_CONFIRMED:
            return False, DispatchAcquireResult(
                acquired=False,
                state=STATE_CONFIRMED,
                slot_key=slot_key,
                dispatch_id=str(cur.get("dispatch_id") or ""),
                owner=str(cur.get("dispatch_owner") or ""),
                reason="该集已确认入库，后续高画质由独立洗版流程评估",
            )

        cur.update(
            state=STATE_DISPATCHED_PENDING_VERIFY,
            substate="dispatched_awaiting_receipt",
            dispatch_id=new_dispatch_id,
            dispatch_owner=owner,
            dispatched_at=now_iso,
            dispatched_shareurl=str(candidate.url if candidate else "").strip(),
            dispatched_file_name=str(candidate.file_name if candidate else "").strip(),
            dispatched_quality_rank=int(quality_rank or 1),
            dispatched_quality_label=str(quality_label or "unknown"),
            quality_fallback=bool(quality_fallback),
            receipt_status="pending",
            cloud_file_present=False,
            cloud_fid="",
            cloud_file_name="",
            cloud_full_path="",
            cloud_file_size=None,
            media_library_confirmed=False,
            deferred_upgrade_candidate=None,
            last_reason="已派发转存请求，等待转存回执与媒体库入库确认",
            updated_at=now_iso,
        )
        slots[slot_key] = cur
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, DispatchAcquireResult(
            acquired=True,
            state=STATE_DISPATCHED_PENDING_VERIFY,
            slot_key=slot_key,
            dispatch_id=new_dispatch_id,
            owner=owner,
            reason="",
        )

    return _atomic_update_task_extra(db, int(task_id), _mutate, commit=commit)


def record_dispatch_receipt(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    dispatch_id: str,
    receipt_status: str,
    cloud_fid: str = "",
    cloud_file_name: str = "",
    cloud_full_path: str = "",
    cloud_file_size: int | None = None,
    error: str = "",
    now_utc: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """记录已派发槽位的转存回执（`transferred` 仍保持待入库确认，绝不把网盘落盘等同于媒体库入库）。"""
    slot_key = make_slot_key(season, episode)
    now_iso = _to_utc_iso(_ensure_utc(now_utc))
    clean_err = scrub_sensitive_text(str(error or "").strip())[:240]

    def _mutate(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        cur = state_doc["slots"].get(slot_key)
        if (
            not isinstance(cur, dict)
            or cur.get("state") != STATE_DISPATCHED_PENDING_VERIFY
            or str(cur.get("dispatch_id") or "") != str(dispatch_id)
        ):
            return False, dict(cur) if isinstance(cur, dict) else {}
        cur["receipt_status"] = str(receipt_status or "unknown")
        if receipt_status == "transferred":
            cur["cloud_file_present"] = True
            if cloud_fid:
                cur["cloud_fid"] = str(cloud_fid).strip()
            if cloud_file_name:
                cur["cloud_file_name"] = str(cloud_file_name).strip()
            if cloud_full_path:
                cur["cloud_full_path"] = str(cloud_full_path).strip()
            if cloud_file_size is not None and not isinstance(cloud_file_size, bool):
                cur["cloud_file_size"] = int(cloud_file_size)
            cur["substate"] = "awaiting_library_before_upgrade" if cur.get("deferred_upgrade_candidate") else "cloud_present_awaiting_library"
            cur["last_reason"] = "文件已转存到 115 网盘，等待媒体库扫描确认入库"
        elif receipt_status == "failed_confirmed":
            cur["substate"] = "transfer_failed_awaiting_reconcile"
            cur["last_reason"] = f"转存明确失败（{clean_err or '上游拒绝'}），待对账确认后重试"
        else:
            cur["receipt_status"] = "unknown"
            cur["substate"] = "receipt_unknown_awaiting_reconcile"
            cur["last_reason"] = f"转存回执不明（{clean_err or '网络中断或超时'}），下轮将先对账核验，严禁盲目重派"
        cur["updated_at"] = now_iso
        state_doc["slots"][slot_key] = cur
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, dict(cur)

    return _atomic_update_task_extra(db, int(task_id), _mutate, commit=commit)


def release_untransferred_dispatch_slot(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    dispatch_id: str,
    reason: str = "",
    now_utc: datetime | None = None,
    commit: bool = True,
) -> bool:
    """仅当尚未发起外部转存且 `receipt_status == 'pending'` 时释放派发锁，回到待找态。"""
    slot_key = make_slot_key(season, episode)
    now_iso = _to_utc_iso(_ensure_utc(now_utc))
    clean_reason = scrub_sensitive_text(str(reason or "").strip())[:240]

    def _mutate(extra: dict[str, Any]) -> tuple[bool, bool]:
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        cur = state_doc["slots"].get(slot_key)
        if not isinstance(cur, dict):
            return False, False
        if (
            cur.get("state") != STATE_DISPATCHED_PENDING_VERIFY
            or str(cur.get("dispatch_id") or "") != str(dispatch_id)
            or cur.get("receipt_status") != "pending"
            or bool(cur.get("cloud_file_present"))
        ):
            return False, False
        cur.update(
            state=STATE_WAITING_SEARCH,
            substate="",
            dispatch_id="",
            dispatch_owner="",
            dispatched_at=None,
            dispatched_shareurl="",
            dispatched_file_name="",
            dispatched_quality_rank=1,
            dispatched_quality_label="unknown",
            receipt_status="",
            cloud_file_present=False,
            cloud_fid="",
            cloud_file_name="",
            cloud_full_path="",
            cloud_file_size=None,
            deferred_upgrade_candidate=None,
            last_reason=clean_reason or "转存前已跳过，退回待找状态",
            updated_at=now_iso,
        )
        state_doc["slots"][slot_key] = cur
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, True

    return _atomic_update_task_extra(db, int(task_id), _mutate, commit=commit)


def _trigger_ingest_compensation(
    task: Task,
    season: int,
    episode: int,
    slot_snapshot: dict[str, Any],
    ingest_compensator: Callable[[Task, int, int, dict[str, Any]], Any] | None,
) -> bool:
    if not callable(ingest_compensator):
        return False
    try:
        ingest_compensator(task, season, episode, slot_snapshot)
        return True
    except Exception as exc:
        logger.warning(
            "drama_gap_fill ingest compensation failed task_id=%s S%02dE%02d err=%s",
            getattr(task, "id", None),
            season,
            episode,
            scrub_sensitive_text(str(exc)),
        )
        return False


def _run_wash_handoff(
    db: Session,
    task: Task,
    season: int,
    episode: int,
    slot_entry: Mapping[str, Any],
    upgrade_cand: Mapping[str, Any],
    wash_evaluator: Callable[[Task, int, int, dict[str, Any], dict[str, Any]], dict[str, Any]] | None,
    now: datetime,
) -> dict[str, Any]:
    if callable(wash_evaluator):
        return dict(wash_evaluator(task, season, episode, dict(slot_entry), dict(upgrade_cand)) or {})
    return evaluate_confirmed_slot_upgrade_handoff(
        db, task, season=season, episode=episode, slot_entry=slot_entry, upgrade_candidate=upgrade_cand, now_utc=now,
    )


def _probe_cloud_presence(
    task: Task,
    season: int,
    episode: int,
    cur_ro: Mapping[str, Any],
    cloud_probe: Callable[[Task, int, int, dict[str, Any]], CloudReconcileResult] | None,
) -> CloudReconcileResult:
    if bool(cur_ro.get("cloud_file_present")):
        return CloudReconcileResult(
            status="present",
            fid=str(cur_ro.get("cloud_fid") or ""),
            file_name=str(cur_ro.get("cloud_file_name") or ""),
            full_path=str(cur_ro.get("cloud_full_path") or ""),
            file_size=_positive_int(cur_ro.get("cloud_file_size")),
            reason="云端文件已确认存在",
        )
    if callable(cloud_probe):
        try:
            return cloud_probe(task, season, episode, dict(cur_ro))
        except Exception as exc:
            logger.warning("drama_gap_fill cloud_probe failed task_id=%s S%02dE%02d err=%s", getattr(task, "id", None), season, episode, scrub_sensitive_text(str(exc)))
            return CloudReconcileResult(status="unknown", reason=scrub_sensitive_text(str(exc)))
    return CloudReconcileResult(status="unknown", reason="暂无法读取网盘实时目录")


def _can_requeue_absent_slot(cur_ro: Mapping[str, Any], now: datetime) -> tuple[bool, str]:
    rstat = str(cur_ro.get("receipt_status") or "").strip().lower()
    if rstat == "failed_confirmed":
        return True, "经 115 网盘实时对账确认上次转存未落盘且明确失败，已退回待找并进入退避"
    if rstat == "unknown":
        return True, "经 115 网盘实时对账确认回执不明的派发未落盘，已安全解除占位并退回待找"
    if rstat in ("", "pending"):
        dispatched_dt = _parse_utc_iso(cur_ro.get("dispatched_at"))
        if dispatched_dt is None or (now - dispatched_dt) >= timedelta(seconds=PENDING_ABSENT_RECONCILE_GRACE_SECONDS):
            return True, "经 115 网盘实时对账确认残留待回执槽位未落盘，已安全解除死锁并退回待找"
        return False, "派发刚发出仍在落盘观察窗口内，保守保持待确认态"
    return False, "转存结果待进一步核实，保守保持待确认态不重复派发"


def reconcile_dispatched_slot(
    db: Session,
    task: Task,
    *,
    season: int,
    episode: int,
    emby_confirmed_episodes: Iterable[Any] | None = None,
    cloud_probe: Callable[[Task, int, int, dict[str, Any]], CloudReconcileResult] | None = None,
    ingest_compensator: Callable[[Task, int, int, dict[str, Any]], Any] | None = None,
    wash_evaluator: Callable[[Task, int, int, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """对账 `dispatched_pending_verify` 槽位：先核媒体库，再核 115 网盘；明确 absent 解死锁，probe unknown 保守不重派。"""
    task_id = _require_task_id(task)
    slot_key = make_slot_key(season, episode)
    now = _ensure_utc(now_utc)
    now_iso = _to_utc_iso(now)

    extra_ro = _load_fresh_extra(db, task)
    cur_ro = _normalize_gap_state(extra_ro.get(GAP_FILL_STATE_KEY))["slots"].get(slot_key)
    if not isinstance(cur_ro, dict) or cur_ro.get("state") != STATE_DISPATCHED_PENDING_VERIFY:
        return {"slot_key": slot_key, "state": cur_ro.get("state") if isinstance(cur_ro, dict) else STATE_WAITING_SEARCH, "action": "noop", "re_dispatched": False}
    expected_did = str(cur_ro.get("dispatch_id") or "")
    expected_rstat = str(cur_ro.get("receipt_status") or "")

    confirmed_eps = resolve_confirmed_library_episodes(db, task, season=season, emby_confirmed_episodes=emby_confirmed_episodes)
    if int(episode) in confirmed_eps:
        deferred = cur_ro.get("deferred_upgrade_candidate")
        deferred_snap = dict(deferred) if isinstance(deferred, Mapping) else None
        wash_result = _run_wash_handoff(db, task, season, episode, cur_ro, deferred_snap, wash_evaluator, now) if deferred_snap is not None else None

        def _confirm_mutator(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
            state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
            slot = state_doc["slots"].get(slot_key)
            if not isinstance(slot, dict) or slot.get("state") != STATE_DISPATCHED_PENDING_VERIFY or str(slot.get("dispatch_id") or "") != expected_did:
                return False, {"slot_key": slot_key, "state": slot.get("state") if isinstance(slot, dict) else "", "action": "noop"}
            slot.update(
                state=STATE_CONFIRMED,
                substate="confirmed",
                cloud_file_present=True,
                media_library_confirmed=True,
                confirmed_at=now_iso,
                last_reason=f"已核验第 {season} 季第 {episode} 集入库，补漏结单",
                updated_at=now_iso,
            )
            queued_ticket = None
            if wash_result is not None:
                queued_ticket = _enqueue_wash_handoff_in_extra(extra, state_doc, slot=slot, wash_result=wash_result, season=season, episode=episode, now_iso=now_iso)
                cur_def = slot.get("deferred_upgrade_candidate")
                if not isinstance(cur_def, Mapping) or _candidate_rank_tuple(cur_def) <= _candidate_rank_tuple(deferred_snap):
                    slot["deferred_upgrade_candidate"] = None
            state_doc["slots"][slot_key] = slot
            extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
            return True, {
                "slot_key": slot_key,
                "state": STATE_CONFIRMED,
                "action": "confirmed_and_wash_handoff" if wash_result is not None else "confirmed",
                "wash_handoff": wash_result,
                "wash_ticket": queued_ticket,
                "re_dispatched": False,
            }

        return _atomic_update_task_extra(db, task_id, _confirm_mutator, commit=commit)

    probe_res = _probe_cloud_presence(task, season, episode, cur_ro, cloud_probe)
    if probe_res.status == "present":
        comp_called = _trigger_ingest_compensation(task, season, episode, dict(cur_ro), ingest_compensator)

        def _present_mutator(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
            state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
            slot = state_doc["slots"].get(slot_key)
            if not isinstance(slot, dict) or slot.get("state") != STATE_DISPATCHED_PENDING_VERIFY or str(slot.get("dispatch_id") or "") != expected_did:
                return False, {"slot_key": slot_key, "state": slot.get("state") if isinstance(slot, dict) else "", "action": "noop"}
            slot["cloud_file_present"] = True
            if probe_res.fid:
                slot["cloud_fid"] = probe_res.fid
            if probe_res.file_name:
                slot["cloud_file_name"] = probe_res.file_name
            if probe_res.full_path:
                slot["cloud_full_path"] = probe_res.full_path
            if probe_res.file_size is not None:
                slot["cloud_file_size"] = int(probe_res.file_size)
            if slot.get("receipt_status") in ("", "pending", "unknown"):
                slot["receipt_status"] = "reconciled_cloud_present"
            if comp_called:
                slot["ingest_compensation_count"] = int(slot.get("ingest_compensation_count") or 0) + 1
                slot["last_ingest_compensation_at"] = now_iso
            has_deferred = isinstance(slot.get("deferred_upgrade_candidate"), Mapping)
            slot["substate"] = "awaiting_library_before_upgrade" if has_deferred else "cloud_present_awaiting_library"
            slot["last_reason"] = (
                "网盘已落盘但媒体库暂未入库，已触发入库补偿，待确认入库后再评估 4K 洗版"
                if has_deferred
                else "网盘对账确认文件已落盘，等待媒体库入库确认（有文件不等于已入库）"
            )
            slot["updated_at"] = now_iso
            state_doc["slots"][slot_key] = slot
            extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
            return True, {
                "slot_key": slot_key,
                "state": STATE_DISPATCHED_PENDING_VERIFY,
                "action": "reconciled_cloud_present_awaiting_library",
                "cloud_file_present": True,
                "media_library_confirmed": False,
                "ingest_compensated": comp_called,
                "re_dispatched": False,
            }

        return _atomic_update_task_extra(db, task_id, _present_mutator, commit=commit)

    if probe_res.status == "absent":
        can_requeue, requeue_reason = _can_requeue_absent_slot(cur_ro, now)
        if can_requeue:
            cfg = normalize_gap_fill_config(extra_ro.get(GAP_FILL_CONFIG_KEY), strict=False)
            backoff_until = _to_utc_iso(now + timedelta(minutes=int(cfg["search_backoff_minutes"])))

            def _retry_mutator(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
                state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
                slot = state_doc["slots"].get(slot_key)
                if (
                    not isinstance(slot, dict)
                    or slot.get("state") != STATE_DISPATCHED_PENDING_VERIFY
                    or str(slot.get("dispatch_id") or "") != expected_did
                    or str(slot.get("receipt_status") or "") != expected_rstat
                ):
                    return False, {"slot_key": slot_key, "state": slot.get("state") if isinstance(slot, dict) else "", "action": "noop"}
                slot.update(
                    state=STATE_WAITING_SEARCH,
                    substate="reconciled_absent_backoff",
                    dispatch_id="",
                    dispatch_owner="",
                    dispatched_at=None,
                    dispatched_shareurl="",
                    dispatched_file_name="",
                    dispatched_quality_rank=1,
                    dispatched_quality_label="unknown",
                    receipt_status="",
                    cloud_file_present=False,
                    cloud_fid="",
                    cloud_file_name="",
                    cloud_full_path="",
                    cloud_file_size=None,
                    deferred_upgrade_candidate=None,
                    best_candidate=None,
                    next_retry_at=backoff_until,
                    reconcile_absent_count=int(slot.get("reconcile_absent_count") or 0) + 1,
                    last_reconciled_at=now_iso,
                    last_reason=requeue_reason,
                    updated_at=now_iso,
                )
                state_doc["slots"][slot_key] = slot
                extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
                return True, {
                    "slot_key": slot_key,
                    "state": STATE_WAITING_SEARCH,
                    "action": "reconciled_absent_requeued",
                    "next_retry_at": backoff_until,
                    "reason": requeue_reason,
                    "re_dispatched": False,
                }

            return _atomic_update_task_extra(db, task_id, _retry_mutator, commit=commit)

    return {
        "slot_key": slot_key,
        "state": STATE_DISPATCHED_PENDING_VERIFY,
        "action": "awaiting_reconcile_hold",
        "cloud_file_present": False,
        "media_library_confirmed": False,
        "re_dispatched": False,
        "reason": "转存结果待进一步核实，保守保持待确认态不重复派发",
    }


def _persist_confirmed_wash_handoff(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    wash: Mapping[str, Any],
    now_iso: str,
    commit: bool,
) -> dict[str, Any] | None:
    slot_key = make_slot_key(season, episode)

    def _mutate(extra: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        slot = state_doc["slots"].get(slot_key)
        if not isinstance(slot, dict) or slot.get("state") != STATE_CONFIRMED:
            return False, None
        ticket = _enqueue_wash_handoff_in_extra(extra, state_doc, slot=slot, wash_result=wash, season=season, episode=episode, now_iso=now_iso)
        slot["updated_at"] = now_iso
        state_doc["slots"][slot_key] = slot
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, ticket

    return _atomic_update_task_extra(db, task_id, _mutate, commit=commit)


def handle_candidate_for_active_slot(
    db: Session,
    task: Task,
    *,
    season: int,
    episode: int,
    candidate: GapCandidate,
    emby_confirmed_episodes: Iterable[Any] | None = None,
    ingest_compensator: Callable[[Task, int, int, dict[str, Any]], Any] | None = None,
    wash_evaluator: Callable[[Task, int, int, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """处理发往已派发或已确认槽位的新候选（核心收口：已转存但 Emby 未入库时 4K 到达绝不并发第 2 次转存）。"""
    task_id = _require_task_id(task)
    slot_key = make_slot_key(season, episode)
    now = _ensure_utc(now_utc)
    now_iso = _to_utc_iso(now)

    details_ro = _load_tmdb_details_for_task(db, task)
    season_cnt = max(1, len(_count_tmdb_regular_seasons(details_ro)))
    tmdb_names = _extract_tmdb_names(task, details_ro)
    exp_set, _exp_reason = resolve_expected_aired_in_scope(task, season=season, tmdb_details=details_ro, today=now.astimezone(resolve_local_timezone()).date())
    if exp_set and int(episode) not in exp_set:
        return {"slot_key": slot_key, "action": "rejected_candidate", "reason": "reject_out_of_expected_scope", "dispatched": False}
    validation = validate_gap_candidate(
        candidate, task=task, target_season=season, target_episode=episode,
        tmdb_names=tmdb_names, tmdb_season_count=season_cnt,
        expected_aired_episodes=len(exp_set) if exp_set else None,
    )
    if not validation.accepted or validation.quality is None:
        return {"slot_key": slot_key, "action": "rejected_candidate", "reason": validation.reason, "dispatched": False}

    cand_obj = _candidate_dict(candidate, validation.quality, now_iso=now_iso)
    extra_ro = _load_fresh_extra(db, task)
    cur_ro = _normalize_gap_state(extra_ro.get(GAP_FILL_STATE_KEY))["slots"].get(slot_key)
    if not isinstance(cur_ro, dict):
        return {"slot_key": slot_key, "action": "slot_not_active", "dispatched": False}

    cur_state = cur_ro.get("state")
    if cur_state == STATE_DISPATCHED_PENDING_VERIFY:
        confirmed_eps = resolve_confirmed_library_episodes(db, task, season=season, emby_confirmed_episodes=emby_confirmed_episodes)
        if int(episode) in confirmed_eps:
            rec = reconcile_dispatched_slot(
                db, task, season=season, episode=episode, emby_confirmed_episodes=emby_confirmed_episodes,
                ingest_compensator=ingest_compensator, wash_evaluator=wash_evaluator, now_utc=now, commit=commit,
            )
            if rec.get("state") == STATE_CONFIRMED:
                fresh_slot = _normalize_gap_state(_load_fresh_extra(db, task).get(GAP_FILL_STATE_KEY))["slots"].get(slot_key) or cur_ro
                wash = _run_wash_handoff(db, task, season, episode, fresh_slot, cand_obj, wash_evaluator, now)
                ticket = _persist_confirmed_wash_handoff(db, task_id=task_id, season=season, episode=episode, wash=wash, now_iso=now_iso, commit=commit)
                return {"slot_key": slot_key, "state": STATE_CONFIRMED, "action": "confirmed_then_handoff_to_wash", "wash_handoff": wash, "wash_ticket": ticket, "dispatched": False}

        comp_called = _trigger_ingest_compensation(task, season, episode, dict(cur_ro), ingest_compensator)

        def _defer_mutator(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
            state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
            slot = state_doc["slots"].get(slot_key)
            if not isinstance(slot, dict) or slot.get("state") != STATE_DISPATCHED_PENDING_VERIFY:
                return False, {"slot_key": slot_key, "action": "state_changed", "dispatched": False}
            if int(cand_obj["quality_rank"]) > int(slot.get("dispatched_quality_rank") or 1):
                if _candidate_rank_tuple(cand_obj) > _candidate_rank_tuple(slot.get("deferred_upgrade_candidate")):
                    slot["deferred_upgrade_candidate"] = cand_obj
                if str(slot.get("receipt_status") or "") in ("", "pending", "transferred", "reconciled_cloud_present"):
                    slot["substate"] = "awaiting_library_before_upgrade"
                slot["last_reason"] = (
                    f"已转存但媒体库暂未入库，已拦截 {cand_obj['quality_label']} 并发二次转存，"
                    "先完成首次入库补偿再交独立洗版队列"
                )
            if comp_called:
                slot["ingest_compensation_count"] = int(slot.get("ingest_compensation_count") or 0) + 1
                slot["last_ingest_compensation_at"] = now_iso
            slot["last_search_at"] = now_iso
            slot["updated_at"] = now_iso
            state_doc["slots"][slot_key] = slot
            extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
            return True, {
                "slot_key": slot_key,
                "state": STATE_DISPATCHED_PENDING_VERIFY,
                "action": "deferred_until_confirmed",
                "ingest_compensated": comp_called,
                "deferred_upgrade_candidate": slot.get("deferred_upgrade_candidate"),
                "dispatched": False,
            }

        return _atomic_update_task_extra(db, task_id, _defer_mutator, commit=commit)

    if cur_state == STATE_CONFIRMED:
        wash = _run_wash_handoff(db, task, season, episode, cur_ro, cand_obj, wash_evaluator, now)
        ticket = _persist_confirmed_wash_handoff(db, task_id=task_id, season=season, episode=episode, wash=wash, now_iso=now_iso, commit=commit)
        return {
            "slot_key": slot_key,
            "state": STATE_CONFIRMED,
            "action": "handoff_to_wash" if wash.get("should_wash") else "skipped_already_confirmed",
            "wash_handoff": wash,
            "wash_ticket": ticket,
            "dispatched": False,
        }

    return {"slot_key": slot_key, "state": cur_state, "action": "slot_not_dispatched_or_confirmed", "dispatched": False}


def _persist_waiting_quality(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    cand_obj: dict[str, Any],
    wait_max_hours: int,
    wait_cutoff_time: str,
    scanned_fps: list[str],
    attempts_delta: int,
    target_q: str,
    now: datetime,
    commit: bool,
) -> dict[str, Any]:
    """首次进入 `waiting_quality` 时持久化 `first_seen_at` 与 `wait_deadline_at`，重启/换链/重跑绝不重置。"""
    slot_key = make_slot_key(season, episode)
    now_iso = _to_utc_iso(now)

    def _mutate(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        cur = state_doc["slots"].get(slot_key) or _new_slot_entry(task_id, season, episode, state=STATE_WAITING_QUALITY, now_iso=now_iso)
        if cur.get("state") in (STATE_DISPATCHED_PENDING_VERIFY, STATE_CONFIRMED):
            return False, dict(cur)
        if not cur.get("first_seen_at") or not cur.get("wait_deadline_at"):
            deadline = compute_gap_wait_deadline(now, wait_max_hours=wait_max_hours, wait_cutoff_time=wait_cutoff_time)
            cur["first_seen_at"] = now_iso
            cur["wait_deadline_at"] = _to_utc_iso(deadline)
        cur["state"] = STATE_WAITING_QUALITY
        cur["substate"] = "waiting_higher_quality"
        if _candidate_rank_tuple(cand_obj) >= _candidate_rank_tuple(cur.get("best_candidate")):
            cur["best_candidate"] = cand_obj
        cur["attempts_used"] = int(cur.get("attempts_used") or 0) + attempts_delta
        cur["total_attempts"] = int(cur.get("total_attempts") or 0) + attempts_delta
        cur["last_search_at"] = now_iso
        cur["next_retry_at"] = None
        cur["no_candidate_streak"] = 0
        cur["scanned_package_fingerprints"] = scanned_fps[-MAX_SCANNED_PACKAGE_FPS:]
        cur["last_reason"] = f"已有 {cand_obj['quality_label']} 候选，正在等待 {target_q.upper()} 画质（截止 {cur['wait_deadline_at']}）"
        cur["updated_at"] = now_iso
        state_doc["slots"][slot_key] = cur
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, dict(cur)

    return _atomic_update_task_extra(db, task_id, _mutate, commit=commit)


def _persist_waiting_search_backoff(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    scanned_fps: list[str],
    attempts_delta: int,
    backoff_minutes: int,
    reason: str,
    now: datetime,
    commit: bool,
) -> dict[str, Any]:
    slot_key = make_slot_key(season, episode)
    now_iso = _to_utc_iso(now)

    def _mutate(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        cur = state_doc["slots"].get(slot_key) or _new_slot_entry(task_id, season, episode, state=STATE_WAITING_SEARCH, now_iso=now_iso)
        if cur.get("state") in (STATE_DISPATCHED_PENDING_VERIFY, STATE_CONFIRMED):
            return False, dict(cur)
        streak = int(cur.get("no_candidate_streak") or 0) + 1
        mult = min(8, 2 ** max(0, streak - 1))
        next_retry = _to_utc_iso(now + timedelta(minutes=int(backoff_minutes) * mult))
        cur.update(
            state=STATE_WAITING_SEARCH,
            substate="search_backoff",
            no_candidate_streak=streak,
            attempts_used=int(cur.get("attempts_used") or 0) + attempts_delta,
            total_attempts=int(cur.get("total_attempts") or 0) + attempts_delta,
            last_search_at=now_iso,
            next_retry_at=next_retry,
            scanned_package_fingerprints=scanned_fps[-MAX_SCANNED_PACKAGE_FPS:],
            last_reason=scrub_sensitive_text(reason)[:240],
            updated_at=now_iso,
        )
        state_doc["slots"][slot_key] = cur
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, dict(cur)

    return _atomic_update_task_extra(db, task_id, _mutate, commit=commit)


def _execute_dispatch_and_record(
    db: Session,
    task: Task,
    *,
    season: int,
    episode: int,
    candidate: GapCandidate,
    quality_rank: int,
    quality_label: str,
    quality_fallback: bool,
    dispatch_transfer: Callable[[Task, int, int, GapCandidate, str], dict[str, Any]],
    now: datetime,
    commit: bool,
) -> dict[str, Any]:
    task_id = _require_task_id(task)
    if excluded_gap_content(candidate) or blocked_slots(_load_fresh_extra(db, task), {(season, episode)}):
        return dict(slot_key=make_slot_key(season, episode), action="rejected_candidate", dispatched=False)
    acq = try_acquire_dispatch_slot(
        db, task_id=task_id, season=season, episode=episode, source="gap_fill",
        candidate=candidate, quality_rank=quality_rank, quality_label=quality_label,
        quality_fallback=quality_fallback, now_utc=now, commit=commit,
    )
    if not acq.acquired:
        return {
            "slot_key": acq.slot_key,
            "state": acq.state,
            "action": "skipped_dispatch_locked",
            "dispatched": False,
            "reason": acq.reason,
            "deferred_upgrade_recorded": acq.deferred_upgrade_recorded,
        }

    sent = False
    try:
        from app.services.drama_gap_delivery import GapDeliveryDispatcher, GapDeliveryRequest

        request = GapDeliveryRequest(task, frozenset({(season, episode)}), season, ("share",))

        def deliver(req):
            nonlocal sent
            sent = True
            return dispatch_transfer(req.task, season, episode, candidate, acq.dispatch_id)

        ret = GapDeliveryDispatcher(share=deliver).dispatch(request) or {}
    except Exception as exc:
        clean_exc = scrub_sensitive_text(str(exc))
        if not sent:
            release_untransferred_dispatch_slot(db, task_id=task_id, season=season, episode=episode,
                                                dispatch_id=acq.dispatch_id, now_utc=now, commit=commit)
            raise
        logger.warning("drama_gap_fill dispatch_transfer ambiguous/error task_id=%s %s err=%s", task_id, acq.slot_key, clean_exc)
        record_dispatch_receipt(
            db, task_id=task_id, season=season, episode=episode, dispatch_id=acq.dispatch_id,
            receipt_status="unknown", error=clean_exc, now_utc=now, commit=commit,
        )
        return {"slot_key": acq.slot_key, "state": STATE_DISPATCHED_PENDING_VERIFY, "action": "dispatched_receipt_unknown", "dispatch_id": acq.dispatch_id, "dispatched": True}

    if not sent or ret.get("dispatched") is False or ret.get("status") == "rejected":
        release_untransferred_dispatch_slot(db, task_id=task_id, season=season, episode=episode,
                                            dispatch_id=acq.dispatch_id, now_utc=now, commit=commit)
        return dict(slot_key=acq.slot_key, state=STATE_WAITING_SEARCH, action="dispatch_rejected", dispatched=False)
    raw_status = str(ret.get("status") or ("transferred" if ret.get("ok") else "unknown")).strip().lower()
    receipt_status = "transferred" if raw_status in {"ok", "success", "transferred"} else ("failed_confirmed" if raw_status in {"failed_confirmed", "rejected"} else "unknown")
    record_dispatch_receipt(
        db, task_id=task_id, season=season, episode=episode, dispatch_id=acq.dispatch_id,
        receipt_status=receipt_status, cloud_fid=str(ret.get("fid") or ""),
        cloud_file_name=str(ret.get("file_name") or ""),
        cloud_full_path=str(ret.get("full_path") or ""),
        cloud_file_size=_positive_int(ret.get("file_size")),
        error=scrub_sensitive_text(str(ret.get("error") or "")), now_utc=now, commit=commit,
    )
    return {
        "slot_key": acq.slot_key,
        "state": STATE_DISPATCHED_PENDING_VERIFY,
        "action": f"dispatched_{receipt_status}",
        "dispatch_id": acq.dispatch_id,
        "dispatched": True,
        "quality_fallback": quality_fallback,
    }


def _handle_valid_gap_candidates(
    db: Session,
    task: Task,
    *,
    season: int,
    episode: int,
    best_cand: GapCandidate,
    best_q: MediaQualityInfo,
    should_wait: bool,
    target_rank: int,
    target_q: str,
    wait_h: int,
    cutoff_t: str,
    allow_low_after: bool,
    scanned_fps: list[str],
    attempts: int,
    dispatch_transfer: Callable[[Task, int, int, GapCandidate, str], dict[str, Any]],
    now: datetime,
    commit: bool,
) -> dict[str, Any]:
    task_id = _require_task_id(task)
    slot_key = make_slot_key(season, episode)
    if not should_wait or int(best_q.rank) >= int(target_rank):
        return _execute_dispatch_and_record(
            db, task, season=season, episode=episode, candidate=best_cand,
            quality_rank=best_q.rank, quality_label=best_q.label, quality_fallback=False,
            dispatch_transfer=dispatch_transfer, now=now, commit=commit,
        )

    cand_obj = _candidate_dict(best_cand, best_q, now_iso=_to_utc_iso(now))
    updated_slot = _persist_waiting_quality(
        db, task_id=task_id, season=season, episode=episode, cand_obj=cand_obj,
        wait_max_hours=wait_h, wait_cutoff_time=cutoff_t, scanned_fps=scanned_fps,
        attempts_delta=attempts, target_q=target_q, now=now, commit=commit,
    )
    if updated_slot.get("state") in (STATE_DISPATCHED_PENDING_VERIFY, STATE_CONFIRMED):
        return {
            "slot_key": slot_key,
            "state": str(updated_slot.get("state") or ""),
            "action": "skipped_slot_already_advanced",
            "dispatched": False,
        }
    deadline_dt = _parse_utc_iso(updated_slot.get("wait_deadline_at"))
    if deadline_dt is not None and now >= deadline_dt:
        if allow_low_after:
            stored = _pick_stored_best_candidate(updated_slot) or (best_cand, best_q.rank, best_q.label)
            return _execute_dispatch_and_record(
                db, task, season=season, episode=episode, candidate=stored[0],
                quality_rank=stored[1], quality_label=stored[2], quality_fallback=True,
                dispatch_transfer=dispatch_transfer, now=now, commit=commit,
            )
        return {
            "slot_key": slot_key,
            "state": STATE_WAITING_QUALITY,
            "action": "quality_deadline_low_quality_disallowed",
            "wait_deadline_at": updated_slot.get("wait_deadline_at"),
            "dispatched": False,
        }
    return {
        "slot_key": slot_key,
        "state": STATE_WAITING_QUALITY,
        "action": "waiting_quality",
        "first_seen_at": updated_slot.get("first_seen_at"),
        "wait_deadline_at": updated_slot.get("wait_deadline_at"),
        "dispatched": False,
    }


def _process_single_gap_episode(
    db: Session,
    task: Task,
    *,
    season: int,
    episode: int,
    elig: GapFillEligibility,
    tmdb_names: Sequence[str],
    tmdb_genres: Any,
    expected_aired_count: int,
    budget_limit: int,
    seen_round: set[str],
    search_candidates: Callable[[Task, int, int, int], Sequence[GapCandidate]],
    dispatch_transfer: Callable[[Task, int, int, GapCandidate, str], dict[str, Any]],
    emby_confirmed_episodes: Iterable[Any] | None,
    ingest_compensator: Callable | None,
    wash_evaluator: Callable | None,
    now: datetime,
    commit: bool,
) -> tuple[dict[str, Any], int]:
    task_id = _require_task_id(task)
    slot_key = make_slot_key(season, episode)
    extra = _load_fresh_extra(db, task)
    slot_entry = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))["slots"].get(slot_key)
    cur_state = str(slot_entry.get("state") or STATE_WAITING_SEARCH) if isinstance(slot_entry, dict) else STATE_WAITING_SEARCH

    backoff_min = int(elig.config["search_backoff_minutes"])
    allow_low_after = bool(elig.config["allow_low_quality_after_deadline"])
    should_wait, target_rank, target_q, wait_h, cutoff_t, _policy = _resolve_gap_quality_target(db, task, elig.config, tmdb_genres=tmdb_genres)

    if cur_state == STATE_DISPATCHED_PENDING_VERIFY:
        last_search_dt = _parse_utc_iso(slot_entry.get("last_search_at")) if isinstance(slot_entry, dict) else None
        if budget_limit <= 0 or (last_search_dt is not None and (now - last_search_dt) < timedelta(minutes=backoff_min)):
            return {"slot_key": slot_key, "state": STATE_DISPATCHED_PENDING_VERIFY, "action": "already_dispatched", "dispatched": False}, 0
        prior_dispatched_fp = []
        if isinstance(slot_entry, dict) and str(slot_entry.get("dispatched_shareurl") or "").strip():
            prior_dispatched_fp.append(
                candidate_package_fingerprint(
                    GapCandidate(
                        url=str(slot_entry.get("dispatched_shareurl") or ""),
                        file_name=str(slot_entry.get("dispatched_file_name") or ""),
                        file_size=_positive_int(slot_entry.get("cloud_file_size")),
                    )
                )
            )
        valid, _, attempts, _ = _collect_valid_candidates_within_budget(
            task, season=season, episode=episode, budget=budget_limit, prior_fps=prior_dispatched_fp,
            search_candidates=search_candidates, tmdb_names=tmdb_names,
            tmdb_season_count=elig.tmdb_season_count, expected_aired_count=expected_aired_count,
            seen_round=seen_round,
        )
        if valid:
            return handle_candidate_for_active_slot(
                db, task, season=season, episode=episode, candidate=valid[0][0],
                emby_confirmed_episodes=emby_confirmed_episodes, ingest_compensator=ingest_compensator,
                wash_evaluator=wash_evaluator, now_utc=now, commit=commit,
            ), attempts
        return {"slot_key": slot_key, "state": STATE_DISPATCHED_PENDING_VERIFY, "action": "already_dispatched", "dispatched": False}, attempts

    if cur_state == STATE_CONFIRMED:
        return {"slot_key": slot_key, "state": STATE_CONFIRMED, "action": "already_confirmed", "dispatched": False}, 0

    if cur_state == STATE_WAITING_SEARCH and isinstance(slot_entry, dict):
        next_retry = _parse_utc_iso(slot_entry.get("next_retry_at"))
        if next_retry is not None and now < next_retry:
            return {"slot_key": slot_key, "state": STATE_WAITING_SEARCH, "action": "search_backoff_active", "next_retry_at": slot_entry.get("next_retry_at"), "dispatched": False}, 0

    if budget_limit <= 0:
        if cur_state == STATE_WAITING_QUALITY and isinstance(slot_entry, dict):
            deadline_dt = _parse_utc_iso(slot_entry.get("wait_deadline_at"))
            if deadline_dt is not None and now >= deadline_dt and allow_low_after:
                stored = _pick_stored_best_candidate(slot_entry)
                if stored is not None:
                    return _execute_dispatch_and_record(
                        db, task, season=season, episode=episode, candidate=stored[0],
                        quality_rank=stored[1], quality_label=stored[2], quality_fallback=True,
                        dispatch_transfer=dispatch_transfer, now=now, commit=commit,
                    ), 0
        return {"slot_key": slot_key, "state": cur_state, "action": "task_search_budget_exhausted", "dispatched": False}, 0

    prior_fps = list(slot_entry.get("scanned_package_fingerprints") or ()) if isinstance(slot_entry, dict) else []
    valid, scanned_fps, attempts, rejected_reasons = _collect_valid_candidates_within_budget(
        task, season=season, episode=episode, budget=budget_limit, prior_fps=prior_fps,
        search_candidates=search_candidates, tmdb_names=tmdb_names,
        tmdb_season_count=elig.tmdb_season_count, expected_aired_count=expected_aired_count,
        seen_round=seen_round,
    )
    if valid:
        return _handle_valid_gap_candidates(
            db, task, season=season, episode=episode, best_cand=valid[0][0], best_q=valid[0][1],
            should_wait=should_wait, target_rank=target_rank, target_q=target_q, wait_h=wait_h,
            cutoff_t=cutoff_t, allow_low_after=allow_low_after, scanned_fps=scanned_fps,
            attempts=attempts, dispatch_transfer=dispatch_transfer, now=now, commit=commit,
        ), attempts

    if cur_state == STATE_WAITING_QUALITY and isinstance(slot_entry, dict):
        deadline_dt = _parse_utc_iso(slot_entry.get("wait_deadline_at"))
        if deadline_dt is not None and now >= deadline_dt and allow_low_after:
            stored = _pick_stored_best_candidate(slot_entry)
            if stored is not None:
                return _execute_dispatch_and_record(
                    db, task, season=season, episode=episode, candidate=stored[0],
                    quality_rank=stored[1], quality_label=stored[2], quality_fallback=True,
                    dispatch_transfer=dispatch_transfer, now=now, commit=commit,
                ), attempts
        return {"slot_key": slot_key, "state": STATE_WAITING_QUALITY, "action": "waiting_quality_no_new_candidate", "wait_deadline_at": slot_entry.get("wait_deadline_at"), "dispatched": False}, attempts

    reason_text = f"暂未找到合规单集（已过滤 {len(rejected_reasons)} 条不合规候选），进入退避等待" if rejected_reasons else "暂未搜到新单集候选，进入退避等待"
    updated = _persist_waiting_search_backoff(
        db, task_id=task_id, season=season, episode=episode, scanned_fps=scanned_fps,
        attempts_delta=attempts, backoff_minutes=backoff_min, reason=reason_text, now=now, commit=commit,
    )
    return {"slot_key": slot_key, "state": STATE_WAITING_SEARCH, "action": "no_candidate_backoff", "next_retry_at": updated.get("next_retry_at"), "rejected_reasons": rejected_reasons, "dispatched": False}, attempts


def _extract_tmdb_names(task: Task, tmdb_details: Mapping[str, Any] | None) -> list[str]:
    names: list[str] = []
    for raw in (
        getattr(task, "taskname", None),
        (tmdb_details or {}).get("name") if isinstance(tmdb_details, Mapping) else None,
        (tmdb_details or {}).get("original_name") if isinstance(tmdb_details, Mapping) else None,
    ):
        txt = str(raw or "").strip()
        if txt and txt not in names:
            names.append(txt)
    return names


def _reconcile_all_pending_slots(
    db: Session,
    task: Task,
    *,
    emby_confirmed_episodes: Iterable[Any] | None,
    cloud_probe: Callable[[Task, int, int, dict[str, Any]], CloudReconcileResult] | None,
    ingest_compensator: Callable[[Task, int, int, dict[str, Any]], Any] | None,
    wash_evaluator: Callable[[Task, int, int, dict[str, Any], dict[str, Any]], dict[str, Any]] | None,
    now: datetime,
    commit: bool,
) -> tuple[list[dict[str, Any]], set[str]]:
    reconciled: list[dict[str, Any]] = []
    compensated_slots: set[str] = set()
    extra_before = _load_fresh_extra(db, task)
    slots_before = _normalize_gap_state(extra_before.get(GAP_FILL_STATE_KEY))["slots"]
    for sk, entry in sorted(slots_before.items()):
        if entry.get("state") != STATE_DISPATCHED_PENDING_VERIFY:
            continue
        sn_num = _positive_int(entry.get("season"))
        ep_num = _positive_int(entry.get("episode"))
        if sn_num is None or ep_num is None:
            continue
        rec = reconcile_dispatched_slot(
            db, task, season=sn_num, episode=ep_num, emby_confirmed_episodes=emby_confirmed_episodes,
            cloud_probe=cloud_probe, ingest_compensator=ingest_compensator, wash_evaluator=wash_evaluator,
            now_utc=now, commit=commit,
        )
        if rec.get("ingest_compensated"):
            compensated_slots.add(sk)
        reconciled.append(rec)
    return reconciled, compensated_slots


def run_task_gap_fill(
    db: Session,
    task: Task,
    *,
    search_candidates: Callable[[Task, int, int, int], Sequence[GapCandidate]] | None = None,
    dispatch_transfer: Callable[[Task, int, int, GapCandidate, str], dict[str, Any]] | None = None,
    tmdb_details: dict[str, Any] | None = None,
    emby_confirmed_episodes: Iterable[Any] | None = None,
    cloud_probe: Callable[[Task, int, int, dict[str, Any]], CloudReconcileResult] | None = None,
    ingest_compensator: Callable[[Task, int, int, dict[str, Any]], Any] | None = None,
    wash_evaluator: Callable[[Task, int, int, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """执行单任务 115 普通剧单集漏集补全一轮（优先下一缺集排序，任务级总预算，单集异常绝不堵死后续集）。"""
    from app.services import drama_gap_fill_runtime as rt

    task_id = _require_task_id(task)
    now = _ensure_utc(now_utc)
    now_iso = _to_utc_iso(now)
    details = tmdb_details if isinstance(tmdb_details, dict) else _load_tmdb_details_for_task(db, task)
    elig = evaluate_task_gap_fill_eligibility(db, task, tmdb_details=details)

    if not elig.eligible or elig.target_season is None:
        released = _release_non_115_stale_slots(db, task_id, now_iso=now_iso, commit=commit) if elig.drive_type != "115" else []
        return {"task_id": task_id, "action": "ineligible", "reason": elig.ineligible_reason, "reconciled": released, "dispatched_count": 0, "results": []}

    def eff_search(t, s, e, b):
        if manual_locked(db, t):
            return []
        return search_candidates(t, s, e, b) if search_candidates else rt.search_115_single_episode_candidates(db, t, s, e, b)
    eff_dispatch = dispatch_transfer or (lambda t, s, e, c, d: rt.dispatch_115_gap_transfer(db, t, s, e, c, d))
    eff_probe = cloud_probe if cloud_probe is not None else (
        None if (search_candidates is not None or dispatch_transfer is not None) else (lambda t, s, e, sl: rt.probe_115_slot_cloud_presence(db, t, s, e, sl))
    )
    eff_comp = ingest_compensator if ingest_compensator is not None else (
        None if (search_candidates is not None or dispatch_transfer is not None) else (lambda t, s, e, sl: rt.compensate_gap_slot_ingest(db, t, s, e, sl))
    )

    season = int(elig.target_season)
    reconcile_emby_eps = emby_confirmed_episodes
    missing_confirmed_override: set[int] | None = None
    if emby_confirmed_episodes is None:
        emby_st, emby_eps = rt.probe_external_media_confirmed_episodes(db, task, season=season)
        if emby_st == "ok":
            reconcile_emby_eps = emby_eps
            missing_confirmed_override = resolve_confirmed_library_episodes(db, task, season=season) | emby_eps
        elif emby_st == "error":
            reconcile_emby_eps = set()

    reconciled, compensated_slots = _reconcile_all_pending_slots(
        db, task, emby_confirmed_episodes=reconcile_emby_eps,
        cloud_probe=eff_probe, ingest_compensator=eff_comp, wash_evaluator=wash_evaluator,
        now=now, commit=commit,
    )
    if manual_locked(db, task):
        return dict(task_id=task_id, action="disabled", reason="manual_search_disabled", reconciled=reconciled, dispatched_count=0, results=[])
    if not elig.auto_fill_enabled:
        return {"task_id": task_id, "action": "disabled", "reason": "单集漏集自动补全开关未开启（当前仅支持只读缺口查看）", "reconciled": reconciled, "dispatched_count": 0, "results": []}

    expected_set, expected_reason = resolve_expected_aired_in_scope(task, season=season, tmdb_details=details, today=now.astimezone(resolve_local_timezone()).date())
    if not expected_set:
        return {"task_id": task_id, "action": "no_expected_aired", "reason": expected_reason, "reconciled": reconciled, "dispatched_count": 0, "results": []}

    confirmed_set = (
        missing_confirmed_override
        if missing_confirmed_override is not None
        else resolve_confirmed_library_episodes(db, task, season=season, emby_confirmed_episodes=emby_confirmed_episodes)
    )
    missing_ordered = sorted(expected_set - confirmed_set)
    tmdb_names = _extract_tmdb_names(task, details)
    tmdb_genres = details.get("genres") if isinstance(details, dict) else None

    results: list[dict[str, Any]] = []
    dispatched_count = 0
    remaining_budget = int(elig.config["search_budget_per_run"])
    seen_round: set[str] = set()
    for ep in missing_ordered:
        sk = make_slot_key(season, ep)
        if blocked_slots(_load_fresh_extra(db, task), {(season, ep)}):
            results.append(dict(slot_key=sk, action="skipped_dispatch_locked", dispatched=False))
            continue
        try:
            res, used_attempts = _process_single_gap_episode(
                db, task, season=season, episode=ep, elig=elig, tmdb_names=tmdb_names, tmdb_genres=tmdb_genres,
                expected_aired_count=len(expected_set), budget_limit=remaining_budget, seen_round=seen_round,
                search_candidates=eff_search, dispatch_transfer=eff_dispatch,
                emby_confirmed_episodes=reconcile_emby_eps,
                ingest_compensator=None if sk in compensated_slots else eff_comp,
                wash_evaluator=wash_evaluator, now=now, commit=commit,
            )
            remaining_budget = max(0, remaining_budget - max(0, int(used_attempts)))
        except Exception as exc:
            clean_err = scrub_sensitive_text(str(exc))
            logger.warning("drama_gap_fill 单集处理异常隔离 task_id=%s %s err=%s", task_id, sk, clean_err)
            res = {"slot_key": sk, "state": STATE_WAITING_SEARCH, "action": "episode_error_isolated", "error": clean_err, "dispatched": False}
        if res.get("dispatched"):
            dispatched_count += 1
        results.append(res)

    return {
        "task_id": task_id,
        "season": season,
        "action": "processed",
        "missing_episodes": missing_ordered,
        "reconciled": reconciled,
        "dispatched_count": dispatched_count,
        "results": results,
    }


def guard_regular_episode_dispatch(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    shareurl: str = "",
    filename: str = "",
    file_size: int | None = None,
    now_utc: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """常规追更主链与单集队列统一槽位锁：非 115 零写入且自动解锁，115 原子核验防 TOCTOU。"""
    if int(task_id or 0) <= 0 or int(season or 0) <= 0 or int(episode or 0) <= 0:
        return {"allow_dispatch": True, "acquired": False, "dispatch_id": "", "reason": ""}
    task = db.get(Task, int(task_id))
    if task is None:
        return {"allow_dispatch": True, "acquired": False, "dispatch_id": "", "reason": ""}

    elig = evaluate_task_gap_fill_eligibility(db, task)
    now = _ensure_utc(now_utc)
    now_iso = _to_utc_iso(now)
    if elig.drive_type != "115" or not elig.eligible:
        if elig.drive_type != "115":
            _release_non_115_stale_slots(db, int(task_id), now_iso=now_iso, commit=commit)
        return {"allow_dispatch": True, "acquired": False, "dispatch_id": "", "reason": ""}

    slot_key = make_slot_key(season, episode)
    new_dispatch_id = f"regular_update-{uuid.uuid4().hex[:12]}"
    clean_name = str(filename or "").strip()
    qinfo = parse_media_quality(clean_name or shareurl, file_size=file_size) if (clean_name or shareurl) else None
    q_rank = int(qinfo.rank) if qinfo is not None else 1
    q_label = str(qinfo.label) if qinfo is not None else "unknown"
    cand = GapCandidate(url=shareurl, file_name=clean_name, file_size=file_size) if shareurl else None

    def _atomic_guard(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        cfg = normalize_gap_fill_config(extra.get(GAP_FILL_CONFIG_KEY), strict=False)
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        slots = state_doc["slots"]
        cur = slots.get(slot_key)
        cur_state = str(cur.get("state") or "") if isinstance(cur, dict) else ""
        if not cfg.get("enabled") and cur_state != STATE_DISPATCHED_PENDING_VERIFY:
            return False, {"allow_dispatch": True, "acquired": False, "dispatch_id": "", "state": cur_state, "reason": ""}

        if cur_state == STATE_DISPATCHED_PENDING_VERIFY and isinstance(cur, dict):
            deferred_recorded = False
            if cand is not None and q_rank > int(cur.get("dispatched_quality_rank") or 1):
                cand_obj = _candidate_dict(cand, qinfo, now_iso=now_iso)
                if _candidate_rank_tuple(cand_obj) > _candidate_rank_tuple(cur.get("deferred_upgrade_candidate")):
                    cur["deferred_upgrade_candidate"] = cand_obj
                    if str(cur.get("receipt_status") or "") in ("", "pending", "transferred", "reconciled_cloud_present"):
                        cur["substate"] = "awaiting_library_before_upgrade"
                        cur["last_reason"] = f"已转存待媒体库入库确认，暂存 {cand_obj['quality_label']} 候选待确认后交独立洗版队列"
                    cur["updated_at"] = now_iso
                    slots[slot_key] = cur
                    extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
                    deferred_recorded = True
            return deferred_recorded, {
                "allow_dispatch": False,
                "acquired": False,
                "dispatch_id": str(cur.get("dispatch_id") or ""),
                "state": STATE_DISPATCHED_PENDING_VERIFY,
                "reason": "该集已派发待确认，禁止并发二次转存",
                "deferred_upgrade_recorded": deferred_recorded,
            }

        if cur_state == STATE_CONFIRMED:
            return False, {
                "allow_dispatch": False,
                "acquired": False,
                "dispatch_id": str(cur.get("dispatch_id") or "") if isinstance(cur, dict) else "",
                "state": STATE_CONFIRMED,
                "reason": "该集已确认入库，后续高画质由独立洗版流程评估",
                "deferred_upgrade_recorded": False,
            }

        entry = dict(cur) if isinstance(cur, dict) else _new_slot_entry(int(task_id), season, episode, state=STATE_WAITING_SEARCH, now_iso=now_iso)
        entry.update(
            state=STATE_DISPATCHED_PENDING_VERIFY,
            substate="dispatched_awaiting_receipt",
            dispatch_id=new_dispatch_id,
            dispatch_owner="regular_update",
            dispatched_at=now_iso,
            dispatched_shareurl=str(shareurl or "").strip(),
            dispatched_file_name=clean_name,
            dispatched_quality_rank=q_rank,
            dispatched_quality_label=q_label,
            quality_fallback=False,
            receipt_status="pending",
            cloud_file_present=False,
            media_library_confirmed=False,
            deferred_upgrade_candidate=None,
            last_reason="常规追更已抢占派发槽位，等待转存回执与入库确认",
            updated_at=now_iso,
        )
        slots[slot_key] = entry
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, {
            "allow_dispatch": True,
            "acquired": True,
            "dispatch_id": new_dispatch_id,
            "state": STATE_DISPATCHED_PENDING_VERIFY,
            "reason": "",
            "deferred_upgrade_recorded": False,
        }

    return _atomic_update_task_extra(db, int(task_id), _atomic_guard, commit=commit)


def finish_regular_episode_dispatch(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    dispatch_id: str,
    outcome: str,
    cloud_fid: str = "",
    cloud_file_name: str = "",
    error: str = "",
    now_utc: datetime | None = None,
    commit: bool = True,
) -> None:
    """配合 `guard_regular_episode_dispatch` 在常规主链/单集队列执行完毕后收敛持久派发槽位。"""
    if not dispatch_id or int(task_id or 0) <= 0 or int(season or 0) <= 0 or int(episode or 0) <= 0:
        return
    norm_outcome = str(outcome or "").strip().lower()
    if norm_outcome == "skipped":
        release_untransferred_dispatch_slot(
            db, task_id=int(task_id), season=int(season), episode=int(episode),
            dispatch_id=dispatch_id, reason=error or "常规追更单集跳过", now_utc=now_utc, commit=commit,
        )
        return
    if norm_outcome == "transferred":
        r_status = "transferred"
    elif norm_outcome in {"failed_confirmed", "failed_pre_transfer"}:
        r_status = "failed_confirmed"
    else:
        r_status = "unknown"
    record_dispatch_receipt(
        db, task_id=int(task_id), season=int(season), episode=int(episode), dispatch_id=dispatch_id,
        receipt_status=r_status,
        cloud_fid=cloud_fid, cloud_file_name=cloud_file_name, error=error, now_utc=now_utc, commit=commit,
    )


__all__ = [
    "CONFIRMED_LIBRARY_SOURCE_KINDS",
    "CandidateValidationResult",
    "CloudReconcileResult",
    "DEFAULT_SEARCH_BACKOFF_MINUTES",
    "DEFAULT_SEARCH_BUDGET_PER_RUN",
    "DispatchAcquireResult",
    "GAP_FILL_CONFIG_KEY",
    "GAP_FILL_STATE_KEY",
    "GapCandidate",
    "GapFillEligibility",
    "STATE_CONFIRMED",
    "STATE_DISPATCHED_PENDING_VERIFY",
    "STATE_LABELS_ZH",
    "STATE_WAITING_QUALITY",
    "STATE_WAITING_SEARCH",
    "VALID_SLOT_STATES",
    "candidate_package_fingerprint",
    "compensate_gap_slot_ingest",
    "compute_gap_wait_deadline",
    "default_gap_fill_config",
    "dispatch_115_gap_transfer",
    "evaluate_confirmed_slot_upgrade_handoff",
    "evaluate_task_gap_fill_eligibility",
    "finish_regular_episode_dispatch",
    "guard_regular_episode_dispatch",
    "handle_candidate_for_active_slot",
    "inspect_task_episode_gaps",
    "inspect_tasks_gap_summary",
    "make_slot_key",
    "mark_wash_handoff_consumed",
    "normalize_gap_fill_config",
    "probe_115_slot_cloud_presence",
    "reconcile_dispatched_slot",
    "record_dispatch_receipt",
    "release_untransferred_dispatch_slot",
    "resolve_confirmed_library_episodes",
    "resolve_expected_aired_in_scope",
    "run_scheduled_115_gap_fill_tasks",
    "run_task_gap_fill",
    "search_115_single_episode_candidates",
    "set_task_gap_fill_config",
    "try_acquire_dispatch_slot",
    "validate_gap_candidate",
]
