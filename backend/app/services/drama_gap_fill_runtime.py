"""115 单集漏集补全：真实生产搜源/转存/115 对账/入库补偿回调、只读缺口查询与定时编排入口。"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime
import json
import logging
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.task import Task
from app.services._parts_b7_fix2.binding import manual_locked
from app.services.drama_gap_fill_policy import (
    CloudReconcileResult,
    GAP_FILL_CONFIG_KEY,
    GAP_FILL_STATE_KEY,
    GapCandidate,
    GapFillBatchContext,
    STATE_CONFIRMED,
    STATE_DISPATCHED_PENDING_VERIFY,
    STATE_LABELS_ZH,
    STATE_WAITING_QUALITY,
    STATE_WAITING_SEARCH,
    _atomic_update_task_extra,
    _ensure_utc,
    _load_tmdb_details_for_task,
    _normalize_gap_state,
    _parse_extra_dict,
    _positive_int,
    _prune_gap_slots,
    _session_has_uncommitted_writes,
    _to_utc_iso,
    build_gap_fill_batch_context,
    evaluate_task_gap_fill_eligibility,
    make_slot_key,
    normalize_gap_fill_config,
    resolve_confirmed_library_episodes,
    resolve_expected_aired_in_scope,
)
from app.services.drama_progress_index import extract_progress_entry_from_file
from app.services.drama_quality_policy import resolve_local_timezone

logger = logging.getLogger(__name__)


def _describe_slot_delay_reason(slot: Mapping[str, Any]) -> str:
    explicit = str(slot.get("last_reason") or "").strip()
    if explicit:
        return explicit
    st = str(slot.get("state") or STATE_WAITING_SEARCH)
    if st == STATE_WAITING_QUALITY:
        dl = str(slot.get("wait_deadline_at") or "").strip()
        return f"正在等待更高画质（截止 {dl}）" if dl else "正在等待更高画质"
    if st == STATE_DISPATCHED_PENDING_VERIFY:
        if slot.get("deferred_upgrade_candidate"):
            return "已转存等待媒体库确认入库，确认后再交独立洗版队列评估高画质候选"
        if slot.get("cloud_file_present"):
            return "文件已转存至 115 网盘，等待媒体库扫描确认入库"
        return "已派发转存，等待回执与入库对账确认"
    if st == STATE_CONFIRMED:
        return "已确认入库"
    if slot.get("next_retry_at"):
        return f"暂未找到合适单集，退避等待至 {slot['next_retry_at']}"
    return "待搜索合规单集资源"


def inspect_task_episode_gaps(
    db: Session,
    task: Task,
    *,
    tmdb_details: dict[str, Any] | None = None,
    emby_confirmed_episodes: Iterable[Any] | None = None,
    now_utc: datetime | None = None,
    batch_context: GapFillBatchContext | None = None,
) -> dict[str, Any]:
    """只读查询单任务缺集明细、状态机进度与大白话迟滞原因（零 DB 写入）。"""
    now = _ensure_utc(now_utc)
    details = tmdb_details if isinstance(tmdb_details, dict) else _load_tmdb_details_for_task(db, task)
    elig = evaluate_task_gap_fill_eligibility(db, task, tmdb_details=details, batch_context=batch_context)
    extra = _parse_extra_dict(getattr(task, "extra_json", None))
    state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
    stored_slots = state_doc["slots"]
    wash_q = state_doc.get("wash_handoff_queue") or {}

    expected_eps: list[int] = []
    confirmed_eps: list[int] = []
    missing_eps: list[int] = []
    scope_reason = ""
    if elig.target_season is not None:
        exp_set, scope_reason = resolve_expected_aired_in_scope(
            task,
            season=elig.target_season,
            tmdb_details=details,
            today=now.astimezone(resolve_local_timezone()).date(),
        )
        conf_set = resolve_confirmed_library_episodes(
            db,
            task,
            season=elig.target_season,
            emby_confirmed_episodes=emby_confirmed_episodes,
            batch_context=batch_context,
        )
        expected_eps, confirmed_eps, missing_eps = sorted(exp_set), sorted(conf_set), sorted(exp_set - conf_set)

    slot_views: list[dict[str, Any]] = []
    counts = {
        "missing": len(missing_eps),
        STATE_WAITING_SEARCH: 0,
        STATE_WAITING_QUALITY: 0,
        STATE_DISPATCHED_PENDING_VERIFY: 0,
        STATE_CONFIRMED: 0,
        "wash_queued": sum(1 for v in wash_q.values() if isinstance(v, Mapping) and v.get("status") == "queued"),
    }
    if elig.target_season is not None:
        all_eps = sorted(
            set(missing_eps)
            | {
                int(v["episode"])
                for v in stored_slots.values()
                if _positive_int(v.get("season")) == elig.target_season and _positive_int(v.get("episode")) is not None
            }
        )
        for ep in all_eps:
            sk = make_slot_key(elig.target_season, ep)
            raw_slot = stored_slots.get(sk)
            if isinstance(raw_slot, dict):
                st = str(raw_slot.get("state") or STATE_WAITING_SEARCH)
                view = {
                    "slot_key": sk,
                    "season": elig.target_season,
                    "episode": ep,
                    "state": st,
                    "state_label": STATE_LABELS_ZH.get(st, st),
                    "delay_reason": _describe_slot_delay_reason(raw_slot),
                    "wait_deadline_at": raw_slot.get("wait_deadline_at"),
                    "next_retry_at": raw_slot.get("next_retry_at"),
                    "cloud_file_present": bool(raw_slot.get("cloud_file_present")),
                    "media_library_confirmed": bool(raw_slot.get("media_library_confirmed")) or (ep in confirmed_eps),
                    "has_deferred_upgrade": isinstance(raw_slot.get("deferred_upgrade_candidate"), Mapping),
                    "upgrade_handoff_status": str(raw_slot.get("upgrade_handoff_status") or ""),
                }
            else:
                st = STATE_WAITING_SEARCH
                view = {
                    "slot_key": sk,
                    "season": elig.target_season,
                    "episode": ep,
                    "state": st,
                    "state_label": STATE_LABELS_ZH.get(st, st),
                    "delay_reason": "待搜索合规单集资源",
                    "wait_deadline_at": None,
                    "next_retry_at": None,
                    "cloud_file_present": False,
                    "media_library_confirmed": False,
                    "has_deferred_upgrade": False,
                    "upgrade_handoff_status": "",
                }
            if st in counts:
                counts[st] += 1
            slot_views.append(view)

    if not elig.eligible:
        summary_text = elig.ineligible_reason
    elif scope_reason:
        summary_text = scope_reason
    elif not missing_eps:
        summary_text = f"第 {elig.target_season} 季已播应追集数已全部入库，暂无缺集"
    else:
        mode_note = "已开启自动补漏" if elig.auto_fill_enabled else "仅只读展示（未开启自动补漏）"
        summary_text = f"第 {elig.target_season} 季缺 {len(missing_eps)} 集（优先下一缺集 E{missing_eps[0]:02d}，{mode_note}）"

    return {
        "task_id": int(getattr(task, "id", 0) or 0),
        "task_uid": str(getattr(task, "task_uid", "") or ""),
        "taskname": str(getattr(task, "taskname", "") or ""),
        "tmdb_id": _positive_int(getattr(task, "tmdb_id", None)),
        "eligible_for_auto_fill": elig.eligible,
        "auto_fill_enabled": elig.auto_fill_enabled,
        "ineligible_reason": "" if (elig.eligible and not scope_reason) else (elig.ineligible_reason or scope_reason),
        "target_season": elig.target_season,
        "config": elig.config,
        "expected_aired_episodes": expected_eps,
        "confirmed_episodes": confirmed_eps,
        "missing_episodes": missing_eps,
        "next_gap_episode": missing_eps[0] if missing_eps else None,
        "slots": slot_views,
        "counts": counts,
        "summary_text": summary_text,
    }


def inspect_tasks_gap_summary(
    db: Session,
    tasks: Sequence[Task],
    *,
    tmdb_payload_map: Mapping[tuple[str, int], dict[str, Any] | None] | None = None,
    emby_confirmed_by_task: Mapping[int, Iterable[Any]] | None = None,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """批量只读查询多个任务的缺口与迟滞原因摘要（零 DB 写入，批量预取避免 N 次扫表）。"""
    batch_ctx = build_gap_fill_batch_context(db, tasks) if tasks else None
    out: list[dict[str, Any]] = []
    for task in tasks:
        tid = _positive_int(getattr(task, "tmdb_id", None))
        mt = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower() or "tv"
        details = (tmdb_payload_map or {}).get((mt, tid)) if tid is not None else None
        confirmed = (emby_confirmed_by_task or {}).get(int(getattr(task, "id", 0) or 0))
        out.append(
            inspect_task_episode_gaps(
                db,
                task,
                tmdb_details=details if isinstance(details, dict) else None,
                emby_confirmed_episodes=confirmed,
                now_utc=now_utc,
                batch_context=batch_ctx,
            )
        )
    return out


def _is_memory_sqlite(db: Session) -> bool:
    engine = db.get_bind()
    dialect = getattr(getattr(engine, "dialect", None), "name", "")
    url_str = str(getattr(engine, "url", "") or "")
    return dialect == "sqlite" and (":memory:" in url_str or "mode=memory" in url_str)


def _make_short_session_factory(db: Session) -> Callable[[], Any]:
    if _is_memory_sqlite(db):
        return lambda: nullcontext(db)
    bind = db.get_bind()
    return lambda: Session(bind=bind, autoflush=False)


@contextmanager
def _short_session_scope(db: Session):
    if _is_memory_sqlite(db):
        yield db, False
        return
    short_db = Session(bind=db.get_bind(), autoflush=False)
    try:
        yield short_db, True
    finally:
        short_db.close()


def _attach_passcode_to_url(url: str, passcode: str) -> str:
    clean_url = str(url or "").strip()
    clean_code = str(passcode or "").strip()
    if not clean_url or not clean_code:
        return clean_url
    try:
        parts = urlsplit(clean_url)
        q_pairs = parse_qsl(parts.query, keep_blank_values=True)
        if any(k.lower() in {"password", "pwd"} and str(v or "").strip() for k, v in q_pairs):
            return clean_url
        q_pairs.append(("password", clean_code))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q_pairs), parts.fragment))
    except ValueError as exc:
        logger.debug("drama_gap_fill attach passcode skipped: %s", exc)
        return clean_url


def _resolve_115_account_for_task(db: Session, task: Task) -> DriveAccount | None:
    acc_name = str(getattr(task, "account_name", "") or "").strip()
    if acc_name:
        row = db.scalar(
            select(DriveAccount).where(
                DriveAccount.name == acc_name,
                DriveAccount.drive_type == "115",
                DriveAccount.enabled.is_(True),
            ).limit(1)
        )
        return row
    return db.scalar(
        select(DriveAccount).where(
            DriveAccount.drive_type == "115",
            DriveAccount.enabled.is_(True),
        ).order_by(DriveAccount.id.asc()).limit(1)
    )


def search_115_single_episode_candidates(
    db: Session,
    task: Task,
    season: int,
    episode: int,
    budget: int,
) -> list[GapCandidate]:
    """真实 115 单集搜源回调：通过资源搜索 + 批量分享预览构造带单集文件实证的 GapCandidate。"""
    from app.schemas.task_browse import SharePreviewBatchIn
    from app.services.resource_grouping import expand_suggestions
    from app.services.resource_search import fetch_task_suggestions
    from app.services.share_preview_batch import preview_share_batch
    limit = max(1, min(20, int(budget or 3)))
    title = str(getattr(task, "taskname", "") or "").strip()
    if not title or manual_locked(db, task):
        return []

    queries = [f"{title} S{int(season):02d}E{int(episode):02d}", f"{title} 第{int(episode)}集"]
    seen_urls: set[str] = set()
    raw_hits: list[dict[str, Any]] = []
    short_factory = _make_short_session_factory(db)
    for kw in queries:
        try:
            if manual_locked(db, task):
                break
            items, _changed, _msg = fetch_task_suggestions(
                None,
                keyword=kw,
                deep=0,
                drive_type="115",
                tmdb_id=_positive_int(getattr(task, "tmdb_id", None)),
                media_type="tv",
                season=int(season),
                session_factory=short_factory,
            )
        except Exception as exc:
            logger.warning("drama_gap_fill 115 搜源失败 task_id=%s kw=%s err=%s", getattr(task, "id", None), kw, scrub_sensitive_text(str(exc)))
            continue
        for item in expand_suggestions([x for x in (items or ()) if isinstance(x, dict)]):
            url = str(item.get("shareurl") or "").strip()
            if not url or url in seen_urls:
                continue
            if str(AdapterRegistry.detect_drive_type(url) or "").strip().lower() != "115":
                continue
            seen_urls.add(url)
            raw_hits.append(item)
            if len(raw_hits) >= limit * 2:
                break
        if len(raw_hits) >= limit:
            break

    if not raw_hits or manual_locked(db, task):
        return []

    preview_urls = [str(x["shareurl"]).strip() for x in raw_hits[:limit]]
    try:
        with _short_session_scope(db) as (pv_db, own_pv):
            batch_out, pv_changed = preview_share_batch(
                pv_db,
                SharePreviewBatchIn(
                    shareurls=preview_urls,
                    account_name=getattr(task, "account_name", None),
                    tmdb_id=_positive_int(getattr(task, "tmdb_id", None)),
                    tmdb_media_type="tv",
                ),
            )
            if own_pv and (pv_changed or _session_has_uncommitted_writes(pv_db)):
                pv_db.commit()
    except Exception as exc:
        logger.warning("drama_gap_fill 115 预览失败 task_id=%s err=%s", getattr(task, "id", None), scrub_sensitive_text(str(exc)))
        return []

    preview_map = {str(getattr(it, "shareurl", "") or "").strip(): it for it in (getattr(batch_out, "items", None) or ())}
    candidates: list[GapCandidate] = []
    for hit in raw_hits[:limit]:
        url = str(hit["shareurl"]).strip()
        pv = preview_map.get(url)
        if pv is None or not bool(getattr(pv, "ok", False)) or not bool(getattr(pv, "preview_complete", True)):
            continue
        latest = getattr(pv, "latest_video", None)
        vcount = getattr(pv, "video_count", None)
        root_dirs = tuple(str(x) for x in (getattr(pv, "root_dir_names", None) or ()) if str(x or "").strip())
        files_entries: list[dict[str, Any]] = []
        for dn in root_dirs:
            files_entries.append({"file_name": dn, "is_dir": True})
        if latest is not None and getattr(latest, "name", None):
            files_entries.append(
                {
                    "file_name": str(latest.name),
                    "fid": str(getattr(latest, "fid", "") or ""),
                    "size": _positive_int(getattr(latest, "size", None)),
                    "is_dir": False,
                }
            )
        candidates.append(
            GapCandidate(
                url=url,
                file_name=str(getattr(latest, "name", "") or "") if latest is not None else "",
                fid=str(getattr(latest, "fid", "") or "") if latest is not None else "",
                file_size=_positive_int(getattr(latest, "size", None)) if latest is not None else None,
                share_title=str(getattr(pv, "share_title", None) or hit.get("taskname") or "").strip(),
                files=tuple(files_entries),
                file_count=int(vcount) if isinstance(vcount, int) else None,
                is_bundle=bool((isinstance(vcount, int) and vcount != 1) or root_dirs),
                tmdb_id=_positive_int(getattr(task, "tmdb_id", None)),
                root_dir_names=root_dirs,
                passcode=str(hit.get("passcode") or "").strip(),
            )
        )
    return candidates


def _prepare_gap_transfer_task_data(
    db: Session,
    task: Task,
    acc: DriveAccount,
    candidate: GapCandidate,
    dispatch_id: str,
) -> dict[str, Any]:
    """基于 TaskExecutor._task_to_dict 构造真实单集转存 task_data（复用真实规则、短读会话零写锁）。"""
    from app.extensions.runtime.task_executor_parts.history_and_state import (
        TaskStateHelpersMixin,
        _normalize_transferred_history,
    )
    from app.services.monitor_organize.episode_seq import normalize_exclude_keywords

    task_data = TaskStateHelpersMixin._task_to_dict(task)
    extra_td = dict(task_data.get("extra") or {}) if isinstance(task_data.get("extra"), Mapping) else {}
    custom_tpl_id = str(extra_td.get("custom_naming_template_id") or "").strip()

    with _short_session_scope(db) as (rdb, _own):
        try:
            from app.services.magic_regex import get_enabled_magic_regex_map

            task_data["magic_regex"] = get_enabled_magic_regex_map(rdb)
        except Exception as exc:
            logger.debug("gap_fill load magic_regex skipped: %s", scrub_sensitive_text(str(exc)))
            task_data["magic_regex"] = {}

        try:
            from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

            cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(rdb))
            task_data["disable_guessit_tmdb_fallback_rename"] = bool(cfg.get("disable_guessit_tmdb_fallback_rename") or False)
            task_data["guessit_tmdb_tv_rename_template"] = str(cfg.get("guessit_tmdb_tv_rename_template") or "").strip()
            task_data["guessit_tmdb_movie_rename_template"] = str(cfg.get("guessit_tmdb_movie_rename_template") or "").strip()
        except Exception as exc:
            logger.debug("gap_fill load tmdb_settings skipped: %s", scrub_sensitive_text(str(exc)))
            task_data["disable_guessit_tmdb_fallback_rename"] = False
            task_data["guessit_tmdb_tv_rename_template"] = ""
            task_data["guessit_tmdb_movie_rename_template"] = ""

        try:
            from app.services import system_settings as _sys_settings
            from app.services.drama_episode_slot import read_allow_hdr_variants_coexist
            from app.services.monitor_organize.identify_words import get_global_identify_words

            task_data["allow_hdr_variants_coexist"] = bool(read_allow_hdr_variants_coexist(rdb))
            custom_tpl = _sys_settings.resolve_custom_naming_template(rdb, custom_tpl_id) if custom_tpl_id else None
            if isinstance(custom_tpl, dict):
                if str(custom_tpl.get("tv_template") or "").strip():
                    task_data["guessit_tmdb_tv_rename_template"] = str(custom_tpl["tv_template"]).strip()
                if str(custom_tpl.get("movie_template") or "").strip():
                    task_data["guessit_tmdb_movie_rename_template"] = str(custom_tpl["movie_template"]).strip()
            v_mode = _sys_settings.get_variety_episode_mode(rdb)
            v_pol, v_kws = _sys_settings.get_variety_extra_config(rdb)
            task_data["variety_episode_mode"] = str(extra_td.get("variety_episode_mode") or "").strip() or v_mode
            task_data["variety_extra_policy"] = str(extra_td.get("variety_extra_policy") or "").strip() or v_pol
            raw_task_kws = extra_td.get("variety_extra_keywords")
            task_data["variety_extra_keywords"] = list(raw_task_kws) if isinstance(raw_task_kws, list) and raw_task_kws else list(v_kws or [])
            task_data["global_identify_rules"] = list(get_global_identify_words(rdb) or [])
        except Exception as exc:
            logger.debug("gap_fill load rename policy skipped: %s", scrub_sensitive_text(str(exc)))
            task_data.setdefault("allow_hdr_variants_coexist", False)
            task_data.setdefault("variety_episode_mode", str(extra_td.get("variety_episode_mode") or "per_period"))
            task_data.setdefault("variety_extra_policy", str(extra_td.get("variety_extra_policy") or "same_season"))
            task_data.setdefault("variety_extra_keywords", [])
            task_data.setdefault("global_identify_rules", [])

        details = _load_tmdb_details_for_task(rdb, task)
        if isinstance(details, dict):
            raw_t = details.get("name") or details.get("title")
            if raw_t and str(raw_t).strip():
                task_data["tmdb_series_title"] = str(raw_t).strip()
            if isinstance(details.get("seasons") or details.get("seasons_full"), list):
                task_data["tmdb_tv_seasons"] = details.get("seasons") or details.get("seasons_full")
            if isinstance(details.get("seasons_full"), list):
                task_data["tmdb_tv_seasons_full"] = details.get("seasons_full")

        try:
            from app.services.ingest_ownership import resolve_ingest_ownership

            ownership = resolve_ingest_ownership(
                rdb,
                account_name=acc.name,
                savepath=str(task_data.get("savepath") or getattr(task, "savepath", "") or ""),
            )
            task_data["_ingest_owner"] = ownership.owner
            task_data["_ingest_handoff_rename"] = bool(ownership.handoff_rename)
            task_data["_ingest_handoff_media_refresh"] = bool(ownership.handoff_media_refresh)
            task_data["_ingest_handoff_notify"] = bool(ownership.handoff_notify)
        except Exception as exc:
            logger.debug("gap_fill resolve_ingest_ownership skipped: %s", scrub_sensitive_text(str(exc)))

    share_url = _attach_passcode_to_url(candidate.url, candidate.passcode)
    task_data["task_id"] = int(getattr(task, "id", 0) or 0)
    if task.startfid:
        task_data["_anchor_primary"] = task.shareurl
    task_data["shareurl"] = share_url
    task_data["shareurls"] = [share_url]
    task_data["startfid"] = ""
    task_data["account_name"] = acc.name
    task_data["_runtime_account_id"] = int(acc.id)
    task_data["_runtime_account_name"] = acc.name
    task_data["_runtime_drive_type"] = "115"
    task_data["schedule_prechecked"] = True
    task_data["force_bypass_quality_wait"] = True
    task_data["bypass_runweek"] = True
    task_data["skip_transferred_history_enabled"] = False
    task_data["transferred_history"] = _normalize_transferred_history(task_data.get("transferred_history"))
    task_data["library_existing_episodes"] = set()
    task_data["effective_quality_policy"] = None
    task_data["exclude_keywords"] = normalize_exclude_keywords(extra_td.get("exclude_keywords"))
    raw_skip_unmatched = extra_td.get("tmdb_season_skip_unmatched")
    task_data["tmdb_season_skip_unmatched"] = raw_skip_unmatched if isinstance(raw_skip_unmatched, bool) else False
    task_data["_gap_fill_dispatch_id"] = dispatch_id
    if candidate.fid:
        extra_td["selected_fids"] = [candidate.fid]
    task_data["extra"] = extra_td
    return task_data


def dispatch_115_gap_transfer(db: Session, task: Task, season: int, episode: int,
                              candidate: GapCandidate, dispatch_id: str) -> dict[str, Any]:
    from app.services.drama_writer_scope import task_writer
    with task_writer(db, task, "gap_fill"):
        return _dispatch_admitted(db, task, season, episode, candidate, dispatch_id)


def _dispatch_admitted(db, task, season, episode, candidate, dispatch_id):
    """真实 115 单集转存回调：复用 TaskExecutor + DramaTaskExecutor 落盘，含适配器初始化、账号写锁与后置历史/入库联动。"""
    from app.extensions.runtime.account_manager import DatabaseAccountManager
    from app.extensions.runtime.drama_executor import SkipTask
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.extensions.runtime.task_executor import TaskExecutor
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
    from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled
    from app.services.drama_share_expiry import is_invalid_share

    from app.services.drama_gap_fill_policy import blocked_slots, excluded_gap_content

    if (blocked_slots(_parse_extra_dict(getattr(task, "extra_json", None)), {(season, episode)})
            or excluded_gap_content(candidate) or not str(getattr(candidate, "fid", "") or "").strip()):
        return {"status": "rejected", "dispatched": False}
    assert_external_writes_enabled("115 单集漏集补全转存")
    acc = _resolve_115_account_for_task(db, task)
    if acc is None:
        return {"status": "failed_confirmed", "error": "未找到可用的已启用 115 账号"}

    from app.services.ingest_account_guard import IngestAccountError, recheck_bound_account

    name, generation = acc.name, (acc.id, acc.credential_epoch)
    mgr = DatabaseAccountManager(db)
    adapter = mgr.get_adapter(name)
    if adapter is None:
        return {"status": "failed_confirmed", "error": f"未找到可用的 115 账号适配器（{acc.name}）"}
    if not getattr(adapter, "is_active", False):
        try:
            init_res = adapter.init()
        except Exception as exc:
            return {"status": "failed_confirmed", "error": f"115 账号初始化失败: {scrub_sensitive_text(str(exc))}"}
        if init_res is False or not getattr(adapter, "is_active", False):
            return {"status": "failed_confirmed", "error": f"115 账号（{acc.name}）初始化失败"}

    executor = TaskExecutor(db)
    task_data = _prepare_gap_transfer_task_data(db, task, acc, candidate, dispatch_id)
    savepath = str(task_data.get("savepath") or getattr(task, "savepath", "") or "/").strip() or "/"
    log = ExecutionLog()
    pre_transfer_stages = {"validate_schedule", "share_parse", "get_stoken", "fetch_share_items", "ensure_dest_dir", "plan_transfer"}
    try:
        with acquire_account_write(
            normalize_account_key(name), paths=[savepath],
            owner=f"gap_fill:{getattr(task, 'taskname', '') or getattr(task, 'id', '')}:S{int(season):02d}E{int(episode):02d}",
            wait_seconds=120.0,
        ):
            recheck_bound_account(db, adapter, name, "115", generation)
            tree = executor._execute_drama_task(adapter, task_data, log)
    except IngestAccountError as exc:
        return {"status": "failed_confirmed", "error": str(exc)}
    except SkipTask as exc:
        return {"status": "failed_confirmed", "error": scrub_sensitive_text(str(exc)) or "单集分享跳过转存"}
    except Exception as exc:
        msg = scrub_sensitive_text(str(exc))
        if (log.stage or "") in pre_transfer_stages or is_invalid_share(msg):
            return {"status": "failed_confirmed", "error": msg}
        raise

    entries = getattr(tree, "_transferred_history_entries", None) or []
    first = entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], Mapping) else {}
    saved_cnt = int(getattr(tree, "_transfer_count", 0) or 0)
    if saved_cnt <= 0:
        return {"status": "failed_confirmed", "error": "单集分享未产生可转存文件"}

    # 独立短会话写回转存历史（绝不脏写调用方 db，且次级写史异常绝不将已落盘转存误判为 unknown）
    try:
        with _short_session_scope(db) as (hist_db, own_hist):
            executor._persist_transferred_history(task=task, tree=tree, account_id=int(acc.id), session=hist_db)
            if own_hist:
                hist_db.commit()
    except Exception as exc:
        logger.warning(
            "drama_gap_fill 写回转存历史失败 task_id=%s S%02dE%02d err=%s",
            getattr(task, "id", None), int(season), int(episode), scrub_sensitive_text(str(exc)),
        )

    fname = str(first.get("target_name") or first.get("origin_name") or candidate.file_name or "").strip()
    rel_dir = str(first.get("relative_dir") or "").strip().strip("/")
    full_path = str(first.get("full_path") or "").strip()
    if not full_path and savepath and fname:
        base_sp = savepath.rstrip("/")
        full_path = f"{base_sp}/{rel_dir}/{fname}" if rel_dir else f"{base_sp}/{fname}"
    cloud_fid = str(first.get("saved_fid") or "").strip()
    file_size = _positive_int(first.get("file_size"))

    # 转存成功后立刻触发 STRM/Emby 入库联动补偿，无需苦等下一轮定时对账
    try:
        compensate_gap_slot_ingest(
            db, task, season, episode,
            {"cloud_fid": cloud_fid, "cloud_file_name": fname, "cloud_full_path": full_path},
        )
    except Exception as exc:
        logger.warning(
            "drama_gap_fill 转存后置入库联动触发失败 task_id=%s S%02dE%02d err=%s",
            getattr(task, "id", None), int(season), int(episode), scrub_sensitive_text(str(exc)),
        )

    return {
        "status": "transferred",
        "fid": cloud_fid,
        "file_name": fname,
        "full_path": full_path,
        "file_size": file_size,
    }


def _ls_dir_strict(adapter: Any, cid: str) -> tuple[str, list[Mapping[str, Any]], str]:
    """严格校验 115 ls_dir 响应：仅在 code == 0 且返回完整未截断 list 时返回 ok，否则一律 unknown。"""
    listing = adapter.ls_dir(cid, max_items=0)
    if not isinstance(listing, Mapping):
        return "unknown", [], "115 目录查询返回非结构化响应"
    raw_code = listing.get("code")
    if raw_code is None or isinstance(raw_code, bool):
        return "unknown", [], "115 目录查询缺少有效状态码"
    try:
        code_int = int(raw_code)
    except (TypeError, ValueError):
        return "unknown", [], f"115 目录查询返回非法状态码 code={raw_code}"
    if code_int != 0:
        msg = scrub_sensitive_text(str(listing.get("message") or "").strip())
        suffix = f" ({msg})" if msg else ""
        return "unknown", [], f"115 目录查询返回异常 code={code_int}{suffix}"
    data = listing.get("data")
    if not isinstance(data, Mapping) or not isinstance(data.get("list"), list):
        return "unknown", [], "115 目录查询缺少有效目录列表"
    if bool(data.get("has_more")):
        return "unknown", [], "115 目录列表未拉全（has_more=true），暂不判定缺失"
    items = [x for x in data["list"] if isinstance(x, Mapping)]
    return "ok", items, ""


def _resolve_115_dir_fid_strict(adapter: Any, savepath: str) -> tuple[str, str, str]:
    """从根目录 "0" 逐段调用 adapter.ls_dir 定位保存目录，严禁使用吞错返 [] 的 get_fids。"""
    clean = str(savepath or "").strip().replace("\\", "/").strip("/")
    if not clean:
        return "found", "0", ""
    parts = [p for p in clean.split("/") if p]
    current_cid = "0"
    for seg in parts:
        st, items, err = _ls_dir_strict(adapter, current_cid)
        if st != "ok":
            return "unknown", "", err
        matched_fid = ""
        for item in items:
            name = str(item.get("file_name") or item.get("name") or "").strip()
            if name != seg:
                continue
            is_dir = bool(item.get("dir") or item.get("is_dir")) or (
                "dir" not in item and "is_dir" not in item and item.get("file_type") != 1 and not bool(item.get("file"))
            )
            fid = str(item.get("fid") or item.get("file_id") or "").strip()
            if is_dir and fid:
                matched_fid = fid
                break
        if not matched_fid:
            return "absent", "", f"115 实时目录确认目标保存目录尚不存在（缺失目录：{seg}）"
        current_cid = matched_fid
    return "found", current_cid, ""


def probe_115_slot_cloud_presence(
    db: Session,
    task: Task,
    season: int,
    episode: int,
    slot_entry: Mapping[str, Any],
) -> CloudReconcileResult:
    """真实 115 目录实时对账探针：严格区分 present / absent / unknown（405/429 限流与异常严禁塌缩为 absent）。"""
    from app.extensions.runtime.account_manager import DatabaseAccountManager

    acc = _resolve_115_account_for_task(db, task)
    if acc is None:
        return CloudReconcileResult(status="unknown", reason="未找到可用的已启用 115 账号")
    savepath = str(getattr(task, "savepath", "") or "").strip()
    if not savepath:
        return CloudReconcileResult(status="unknown", reason="任务缺少保存路径")

    try:
        adapter = DatabaseAccountManager(db).get_adapter(acc.name)
        if adapter is None:
            return CloudReconcileResult(status="unknown", reason=f"未找到 115 账号适配器（{acc.name}）")
        if not getattr(adapter, "is_active", False):
            init_res = adapter.init()
            if init_res is False or not getattr(adapter, "is_active", False):
                return CloudReconcileResult(status="unknown", reason=f"115 账号（{acc.name}）初始化失败，暂不判定缺失")

        dir_st, dir_fid, dir_err = _resolve_115_dir_fid_strict(adapter, savepath)
        if dir_st == "unknown":
            return CloudReconcileResult(status="unknown", reason=dir_err)
        if dir_st == "absent":
            return CloudReconcileResult(status="absent", reason=dir_err)

        root_st, items, root_err = _ls_dir_strict(adapter, dir_fid)
        if root_st != "ok":
            return CloudReconcileResult(status="unknown", reason=root_err)

        from app.services import drama_variety as variety
        from app.services.task_savepath_snapshot import is_whole_episode
        want_fid = str(slot_entry.get("cloud_fid") or "").strip()
        dirs_to_scan: list[tuple[str, str]] = []
        sp_base = savepath.rstrip("/")
        for raw in items:
            name = str(raw.get("file_name") or raw.get("name") or "").strip()
            fid = str(raw.get("fid") or raw.get("file_id") or "").strip()
            is_dir = bool(raw.get("dir") or raw.get("is_dir"))
            if is_dir:
                if fid and name:
                    dirs_to_scan.append((fid, f"{sp_base}/{name}"))
                continue
            full_p = f"{sp_base}/{name}"
            if not is_whole_episode(name) or variety.period_of(name):
                continue
            if want_fid and fid == want_fid:
                return CloudReconcileResult(status="present", fid=fid, file_name=name, full_path=full_p, file_size=_positive_int(raw.get("size")))
            parsed = extract_progress_entry_from_file(filename=name, full_path=full_p, fid=fid, default_season=int(season))
            if parsed and int(parsed.get("season") or 0) == int(season) and int(parsed.get("episode") or 0) == int(episode):
                return CloudReconcileResult(status="present", fid=fid, file_name=name, full_path=full_p, file_size=_positive_int(raw.get("size")))

        max_subdirs = 16
        for sub_fid, sub_path in dirs_to_scan[:max_subdirs]:
            sub_st, sub_items, sub_err = _ls_dir_strict(adapter, sub_fid)
            if sub_st != "ok":
                return CloudReconcileResult(status="unknown", reason=sub_err or "子目录对账返回异常")
            for raw in sub_items:
                if bool(raw.get("dir") or raw.get("is_dir")):
                    continue
                name = str(raw.get("file_name") or raw.get("name") or "").strip()
                fid = str(raw.get("fid") or raw.get("file_id") or "").strip()
                full_p = f"{sub_path}/{name}"
                if not is_whole_episode(name) or variety.period_of(name) or variety.excluded(name, sub_path.split("/")):
                    continue
                if want_fid and fid == want_fid:
                    return CloudReconcileResult(status="present", fid=fid, file_name=name, full_path=full_p, file_size=_positive_int(raw.get("size")))
                parsed = extract_progress_entry_from_file(filename=name, full_path=full_p, fid=fid, default_season=int(season))
                if parsed and int(parsed.get("season") or 0) == int(season) and int(parsed.get("episode") or 0) == int(episode):
                    return CloudReconcileResult(status="present", fid=fid, file_name=name, full_path=full_p, file_size=_positive_int(raw.get("size")))
        if len(dirs_to_scan) > max_subdirs:
            return CloudReconcileResult(status="unknown", reason=f"目标目录子目录过多（{len(dirs_to_scan)} > {max_subdirs}），未全量遍历暂不判定缺失")
        return CloudReconcileResult(status="absent", reason="115 实时目录确认不存在该集文件")
    except Exception as exc:
        return CloudReconcileResult(status="unknown", reason=scrub_sensitive_text(str(exc)))


def probe_external_media_confirmed_episodes(
    db: Session,
    task: Task,
    *,
    season: int,
) -> tuple[str, set[int]]:
    """查询已启用的外部 Emby/Jellyfin 媒体服务器真实已入库集号（fail-safe：网络故障返 error 绝不误判为 0 集）。

    Returns:
        ("not_configured" | "ok" | "error", set_of_episodes)
    """
    from app.services.media_post.drivers.emby import Emby

    tmdb_id = _positive_int(getattr(task, "tmdb_id", None))
    if tmdb_id is None or season <= 0:
        return "not_configured", set()

    with _short_session_scope(db) as (rdb, _own):
        targets = list(
            rdb.execute(
                select(ExternalMediaTarget)
                .where(ExternalMediaTarget.enabled.is_(True))
                .order_by(ExternalMediaTarget.id.asc())
            ).scalars().all()
        )
        emby_specs = [
            (str(t.url or "").strip(), str(t.token or "").strip())
            for t in targets
            if str(getattr(t, "kind", "") or "").strip().lower() in {"emby", "jellyfin"}
            and str(getattr(t, "url", "") or "").strip()
            and str(getattr(t, "token", "") or "").strip()
        ]
    if not emby_specs:
        return "not_configured", set()

    confirmed: set[int] = set()
    any_ok = False
    tmdb_str = str(tmdb_id)
    series_name = str(getattr(task, "taskname", "") or "").strip()

    for url, token in emby_specs:
        plugin = Emby(url=url, token=token, probe=False)
        uid = plugin._resolve_visible_user_id()
        endpoint = f"/Users/{uid}/Items" if uid else "/Items"
        headers = plugin._auth_headers()
        try:
            resp = plugin._emby_request(
                "GET",
                endpoint,
                headers=headers,
                params={
                    "IncludeItemTypes": "Series",
                    "Recursive": "true",
                    "Fields": "ProviderIds,Path",
                    "AnyProviderIdEquals": f"tmdb.{tmdb_str}",
                    "Limit": 10,
                },
                timeout=10,
            )
            if resp.status_code != 200 or "application/json" not in str(resp.headers.get("Content-Type") or ""):
                continue
            payload = resp.json()
            series_items = payload.get("Items") if isinstance(payload, dict) else []
            matched_series_ids: list[str] = []
            for item in series_items or []:
                if not isinstance(item, Mapping):
                    continue
                pids = item.get("ProviderIds") if isinstance(item.get("ProviderIds"), Mapping) else {}
                tmdb_val = next((str(v).strip() for k, v in pids.items() if str(k).strip().lower() == "tmdb"), "")
                sid = str(item.get("Id") or "").strip()
                if sid and (not tmdb_val or tmdb_val == tmdb_str):
                    matched_series_ids.append(sid)

            if not matched_series_ids and series_name:
                resp2 = plugin._emby_request(
                    "GET",
                    endpoint,
                    headers=headers,
                    params={
                        "IncludeItemTypes": "Series",
                        "Recursive": "true",
                        "Fields": "ProviderIds,Path",
                        "SearchTerm": series_name,
                        "Limit": 15,
                    },
                    timeout=10,
                )
                if resp2.status_code == 200 and "application/json" in str(resp2.headers.get("Content-Type") or ""):
                    p2 = resp2.json()
                    for item in (p2.get("Items") if isinstance(p2, dict) else []) or []:
                        if not isinstance(item, Mapping):
                            continue
                        pids = item.get("ProviderIds") if isinstance(item.get("ProviderIds"), Mapping) else {}
                        tmdb_val = next((str(v).strip() for k, v in pids.items() if str(k).strip().lower() == "tmdb"), "")
                        sid = str(item.get("Id") or "").strip()
                        if sid and tmdb_val == tmdb_str:
                            matched_series_ids.append(sid)

            target_ok = True
            for sid in matched_series_ids:
                ep_resp = plugin._emby_request(
                    "GET",
                    endpoint,
                    headers=headers,
                    params={
                        "ParentId": sid,
                        "IncludeItemTypes": "Episode",
                        "Recursive": "true",
                        "ParentIndexNumber": int(season),
                        "Fields": "Path",
                        "Limit": 500,
                    },
                    timeout=10,
                )
                if ep_resp.status_code != 200 or "application/json" not in str(ep_resp.headers.get("Content-Type") or ""):
                    target_ok = False
                    break
                ep_payload = ep_resp.json()
                for ep_item in (ep_payload.get("Items") if isinstance(ep_payload, dict) else []) or []:
                    if not isinstance(ep_item, Mapping):
                        continue
                    sn_val = _positive_int(ep_item.get("ParentIndexNumber"))
                    if sn_val is not None and sn_val != int(season):
                        continue
                    ep_start = _positive_int(ep_item.get("IndexNumber"))
                    if ep_start is None:
                        continue
                    ep_end = _positive_int(ep_item.get("IndexNumberEnd")) or ep_start
                    for e_num in range(ep_start, min(ep_end, ep_start + 10) + 1):
                        confirmed.add(e_num)
            if target_ok:
                any_ok = True
        except Exception as exc:
            logger.warning("drama_gap_fill 查询外部媒体库已入库集号失败 task_id=%s err=%s", getattr(task, "id", None), scrub_sensitive_text(str(exc)))

    return ("ok", confirmed) if any_ok else ("error", set())


def compensate_gap_slot_ingest(
    db: Session,
    task: Task,
    season: int,
    episode: int,
    _slot_snapshot: Mapping[str, Any],
) -> bool:
    """真实 Emby/STRM 入库补偿回调：通过统一 BackgroundJobManager 投递追剧后置联动流水线。"""
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.services.background_jobs import background_job_manager
    from app.services.drama_linked_pipeline import run_drama_linked_pipeline

    acc = _resolve_115_account_for_task(db, task)
    savepath = str(getattr(task, "savepath", "") or "").strip()
    task_uid = str(getattr(task, "task_uid", "") or "").strip()
    task_id = _positive_int(getattr(task, "id", None))
    if acc is None or not savepath or not task_uid:
        return False
    acc_id = int(acc.id)

    def _job(_ctx: Any) -> dict[str, Any]:
        return run_drama_linked_pipeline(
            drama_task_uid=task_uid,
            drama_task_id=task_id,
            drama_account_id=acc_id,
            drama_savepath=savepath,
            changed_relative_dirs=None,
            source=f"drama_gap_fill.compensate.S{int(season):02d}E{int(episode):02d}",
            log=ExecutionLog(),
        )

    background_job_manager.submit(
        "sync_trigger",
        _job,
        name=f"漏集入库补偿:{task_uid[:16]}:S{int(season):02d}E{int(episode):02d}",
        max_concurrency=1,
        stoppable=False,
    )
    return True


def run_scheduled_115_gap_fill_tasks(
    db: Session | None = None,
    *,
    now_utc: datetime | None = None,
    search_candidates: Callable[[Task, int, int, int], Sequence[GapCandidate]] | None = None,
    dispatch_transfer: Callable[[Task, int, int, GapCandidate, str], dict[str, Any]] | None = None,
    cloud_probe: Callable[[Task, int, int, dict[str, Any]], CloudReconcileResult] | None = None,
    ingest_compensator: Callable[[Task, int, int, dict[str, Any]], Any] | None = None,
    emby_confirmed_by_task: Mapping[int, Iterable[Any]] | None = None,
) -> dict[str, Any]:
    """定时驱动已显式开启 `gap_fill.enabled=True`（或存在待对账槽位）的 115 普通剧单集漏集补全。

    事务隔离保证：
    - 当 `db is None` 时，先用短读会话枚举任务 ID 并立即关闭，再为每个任务开启独立干净会话执行，
      外网搜源/预览/转存全程零持 SQLite 写锁，且槽位持久化 100% 显式提交不因 `close()` 回滚丢失。
    """
    from app.db.session import SessionLocal
    from app.services.drama_gap_fill import run_task_gap_fill

    eff_now = _ensure_utc(now_utc)
    checked = 0
    dispatched = 0
    reconciled_total = 0
    failed = 0
    task_results: list[dict[str, Any]] = []

    def _task_needs_run(t: Task) -> bool:
        from app.services.drama_share_repair_gates import manual_search_locked
        extra = _parse_extra_dict(getattr(t, "extra_json", None))
        cfg = normalize_gap_fill_config(extra.get(GAP_FILL_CONFIG_KEY), strict=False)
        slots = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))["slots"]
        has_pending = any(s.get("state") == STATE_DISPATCHED_PENDING_VERIFY for s in slots.values())
        return bool(has_pending or (cfg.get("enabled") and not manual_search_locked(t)))

    if db is None:
        with SessionLocal() as list_sess:
            all_tasks = list(
                list_sess.execute(
                    select(Task).where(Task.task_type == "drama", Task.enabled.is_(True)).order_by(Task.id.asc())
                ).scalars().all()
            )
            candidate_ids = [int(t.id) for t in all_tasks if _task_needs_run(t)]

        for tid in candidate_ids:
            checked += 1
            with SessionLocal() as task_sess:
                try:
                    task = task_sess.get(Task, tid)
                    if task is None or not bool(getattr(task, "enabled", False)):
                        continue
                    res = run_task_gap_fill(
                        task_sess,
                        task,
                        search_candidates=search_candidates,
                        dispatch_transfer=dispatch_transfer,
                        emby_confirmed_episodes=(emby_confirmed_by_task or {}).get(int(tid)),
                        cloud_probe=cloud_probe,
                        ingest_compensator=ingest_compensator,
                        now_utc=eff_now,
                        commit=True,
                    )
                    if _session_has_uncommitted_writes(task_sess):
                        task_sess.commit()
                    dispatched += int(res.get("dispatched_count") or 0)
                    reconciled_total += len(res.get("reconciled") or ())
                    task_results.append(res)
                except Exception as exc:
                    task_sess.rollback()
                    failed += 1
                    logger.warning("115 漏集补全定时执行失败 task_id=%s err=%s", tid, scrub_sensitive_text(str(exc)))
        return dict(checked=checked, dispatched=dispatched, reconciled=reconciled_total, failed=failed, results=task_results)

    tasks = list(
        db.execute(
            select(Task).where(Task.task_type == "drama", Task.enabled.is_(True)).order_by(Task.id.asc())
        ).scalars().all()
    )
    for task in tasks:
        if not _task_needs_run(task):
            continue
        checked += 1
        try:
            res = run_task_gap_fill(
                db,
                task,
                search_candidates=search_candidates,
                dispatch_transfer=dispatch_transfer,
                emby_confirmed_episodes=(emby_confirmed_by_task or {}).get(int(task.id)),
                cloud_probe=cloud_probe,
                ingest_compensator=ingest_compensator,
                now_utc=eff_now,
                commit=True,
            )
            dispatched += int(res.get("dispatched_count") or 0)
            reconciled_total += len(res.get("reconciled") or ())
            task_results.append(res)
        except Exception as exc:
            failed += 1
            logger.warning("115 漏集补全定时执行失败 task_id=%s err=%s", getattr(task, "id", None), scrub_sensitive_text(str(exc)))
    return {
        "checked": checked,
        "dispatched": dispatched,
        "reconciled": reconciled_total,
        "failed": failed,
        "results": task_results,
    }


def _enqueue_wash_handoff_in_extra(
    extra: dict[str, Any],
    state_doc: dict[str, Any],
    *,
    slot: dict[str, Any],
    wash_result: Mapping[str, Any],
    season: int,
    episode: int,
    now_iso: str,
) -> dict[str, Any] | None:
    """将确认入库后的高画质候选真实持久化写入独立洗版队列 + pending_episode_share_queue（严禁清空丢弃）。"""
    slot_key = make_slot_key(season, episode)
    slot["upgrade_handoff_status"] = str(wash_result.get("action") or "skipped_by_wash_policy")
    slot["upgrade_handoff_reason"] = scrub_sensitive_text(str(wash_result.get("reason") or ""))[:240]
    if not bool(wash_result.get("should_wash")):
        return None
    cand_url = str(wash_result.get("candidate_url") or "").strip()
    if not cand_url:
        return None
    handoff_id = str(wash_result.get("handoff_id") or f"wash-{slot_key}-{now_iso}")
    wash_q = state_doc.setdefault("wash_handoff_queue", {})
    existing = wash_q.get(slot_key)
    if isinstance(existing, Mapping) and str(existing.get("handoff_id") or "") == handoff_id and str(existing.get("status") or "") in {"queued", "completed"}:
        slot["wash_handoff_id"] = handoff_id
        return dict(existing)

    ticket = {
        "handoff_id": handoff_id,
        "task_id": int(wash_result.get("task_id") or slot.get("task_id") or 0),
        "slot_key": slot_key,
        "season": int(season),
        "episode": int(episode),
        "candidate_url": cand_url,
        "candidate_file_name": str(wash_result.get("candidate_file_name") or "").strip(),
        "candidate_passcode": str(wash_result.get("candidate_passcode") or "").strip(),
        "candidate_file_size": _positive_int(wash_result.get("candidate_file_size")),
        "from_quality": str(wash_result.get("from_quality") or "unknown"),
        "to_quality": str(wash_result.get("to_quality") or "unknown"),
        "old_file_action": str(wash_result.get("old_file_action") or "trash"),
        "status": "queued",
        "queued_at": now_iso,
        "evaluated_at": str(wash_result.get("evaluated_at") or now_iso),
        "reason": slot["upgrade_handoff_reason"],
    }
    wash_q[slot_key] = ticket
    slot["wash_handoff_id"] = handoff_id
    slot["wash_handoff_record"] = dict(ticket)

    raw_queue = extra.get("pending_episode_share_queue")
    queue_items = [dict(x) for x in raw_queue if isinstance(x, Mapping)] if isinstance(raw_queue, list) else []
    queue_items = [
        x for x in queue_items
        if not (bool(x.get("wash_handoff")) and int(x.get("season") or 0) == int(season) and int(x.get("episode") or 0) == int(episode))
    ]
    queue_items.append(
        {
            "url": cand_url,
            "passcode": ticket["candidate_passcode"],
            "season": int(season),
            "episode": int(episode),
            "title": ticket["candidate_file_name"] or f"S{int(season):02d}E{int(episode):02d}",
            "queued_at": now_iso,
            "promote": False,
            "wash_handoff": True,
            "wash_handoff_id": handoff_id,
            "source": "gap_fill_wash_handoff",
            "from_quality": ticket["from_quality"],
            "to_quality": ticket["to_quality"],
        }
    )
    extra["pending_episode_share_queue"] = queue_items[:12]
    return ticket


def mark_wash_handoff_consumed(
    db: Session,
    *,
    task_id: int,
    season: int,
    episode: int,
    handoff_id: str,
    status: str,
    detail: str = "",
    now_utc: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """独立洗版流程消费完移交工单后回写闭环终态（completed / skipped / failed）。"""
    slot_key = make_slot_key(season, episode)
    now_iso = _to_utc_iso(_ensure_utc(now_utc))
    clean_status = str(status or "completed").strip().lower()
    if clean_status not in {"completed", "skipped", "failed"}:
        clean_status = "completed"
    clean_detail = scrub_sensitive_text(str(detail or "").strip())[:240]

    def _mutate(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        wash_q = state_doc.setdefault("wash_handoff_queue", {})
        ticket = wash_q.get(slot_key)
        if not isinstance(ticket, dict) or (handoff_id and str(ticket.get("handoff_id") or "") != str(handoff_id)):
            return False, dict(ticket) if isinstance(ticket, dict) else {}
        ticket["status"] = clean_status
        ticket["consumed_at"] = now_iso
        if clean_detail:
            ticket["consume_detail"] = clean_detail
        wash_q[slot_key] = ticket
        slot = state_doc["slots"].get(slot_key)
        if isinstance(slot, dict):
            slot["upgrade_handoff_status"] = f"wash_{clean_status}"
            if clean_detail:
                slot["upgrade_handoff_reason"] = clean_detail
            slot["wash_handoff_record"] = dict(ticket)
            slot["updated_at"] = now_iso
            state_doc["slots"][slot_key] = slot
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, dict(ticket)

    return _atomic_update_task_extra(db, int(task_id), _mutate, commit=commit)


def _release_non_115_stale_slots(db: Session, task_id: int, *, now_iso: str, commit: bool) -> list[dict[str, Any]]:
    """当任务不再属于 115（例如跨盘容灾切至夸克）时，安全释放历史遗留活跃槽位，防止永久死锁。"""
    def _mutate(extra: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
        state_doc = _normalize_gap_state(extra.get(GAP_FILL_STATE_KEY))
        released: list[dict[str, Any]] = []
        for sk, slot in list(state_doc["slots"].items()):
            if isinstance(slot, dict) and slot.get("state") == STATE_DISPATCHED_PENDING_VERIFY:
                slot.update(
                    state=STATE_WAITING_SEARCH,
                    substate="released_non_115",
                    dispatch_id="",
                    dispatch_owner="",
                    receipt_status="",
                    cloud_file_present=False,
                    last_reason="任务已切换至非 115 网盘，自动释放历史 115 补漏占位",
                    updated_at=now_iso,
                )
                state_doc["slots"][sk] = slot
                released.append({"slot_key": sk, "state": STATE_WAITING_SEARCH, "action": "released_non_115", "re_dispatched": False})
        if not released:
            return False, []
        extra[GAP_FILL_STATE_KEY] = _prune_gap_slots(state_doc)
        return True, released

    return _atomic_update_task_extra(db, task_id, _mutate, commit=commit)


def compact_gap_fill_progress_card(
    db: Session,
    task: Task,
    tmdb_payload: Any = None,
    *,
    batch_context: GapFillBatchContext | None = None,
) -> dict[str, Any]:
    """为追剧进度汇总页提供轻量只读缺口卡片摘要（零 DB 写入，支持批量预取零全表扫）。"""
    v = inspect_task_episode_gaps(
        db,
        task,
        tmdb_details=tmdb_payload if isinstance(tmdb_payload, dict) else None,
        batch_context=batch_context,
    )
    return {
        "eligible_for_auto_fill": v["eligible_for_auto_fill"],
        "auto_fill_enabled": v["auto_fill_enabled"],
        "missing_episodes": v["missing_episodes"],
        "next_gap_episode": v["next_gap_episode"],
        "summary_text": v["summary_text"],
        "counts": v["counts"],
    }


def run_scheduled_gap_fill_safe() -> None:
    """定时调度器薄钩子：执行已开启 115 单集漏集补全的任务并记录脱敏日志。"""
    try:
        res = run_scheduled_115_gap_fill_tasks()
        if res.get("checked"):
            logger.info(
                "115 单集漏集补全定时完成 checked=%s dispatched=%s reconciled=%s failed=%s",
                res.get("checked"), res.get("dispatched"), res.get("reconciled"), res.get("failed"),
            )
    except Exception as exc:
        logger.warning("115 单集漏集补全定时失败: %s", scrub_sensitive_text(str(exc)))


__all__ = [
    "_enqueue_wash_handoff_in_extra",
    "_release_non_115_stale_slots",
    "compact_gap_fill_progress_card",
    "compensate_gap_slot_ingest",
    "dispatch_115_gap_transfer",
    "inspect_task_episode_gaps",
    "inspect_tasks_gap_summary",
    "mark_wash_handoff_consumed",
    "probe_115_slot_cloud_presence",
    "probe_external_media_confirmed_episodes",
    "run_scheduled_115_gap_fill_tasks",
    "run_scheduled_gap_fill_safe",
    "search_115_single_episode_candidates",
]
