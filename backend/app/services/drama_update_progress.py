from __future__ import annotations

import json
import logging
import os
import posixpath
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.schemas.task import DramaUpdateProgressOut
from app.services import library_episode_dedup
from app.services.drama_start_anchor import episode_floor as _episode_floor, task_extra as _parse_task_extra_dict
from app.services.drama_progress_scope import cold_rows, path_anchor, task_payload, title_candidates
from app.services.drama_progress_orders import progress_orders as _progress_orders
from app.services.task_savepath_snapshot import is_whole_episode, snapshot_episode_pairs, snapshot_segments

logger = logging.getLogger(__name__)


try:
    _SH_TZ: Any = ZoneInfo("Asia/Shanghai")
except Exception as _tz_exc:
    logger.debug("ZoneInfo(Asia/Shanghai) unavailable, fallback UTC+8: %s", _tz_exc)
    _SH_TZ = timezone(timedelta(hours=8))


def _parse_air_date(value: Any) -> date | None:
    try:
        s = str(value or "").strip()
        if not s:
            return None
        return date.fromisoformat(s)
    except Exception as _exc:
        logger.debug("handled exception at services/drama_update_progress.py:31: %s", _exc)
        return None


def resolve_tmdb_latest_aired_episode(details: dict[str, Any] | None) -> tuple[int | None, int | None, str | None]:
    if not isinstance(details, dict):
        return None, None, "TMDB 缓存缺失"

    if details.get("episode_group_id"):
        today = datetime.now(_SH_TZ).date()
        aired = [(s["season_number"], e["episode_number"]) for s in details.get("seasons_full", [])
                 for e in s["episodes"] if (_parse_air_date(e.get("air_date")) or today) <= today]
        return (*max(aired), None) if aired else (None, None, "剧集组暂无已播集")
    next_ep = details.get("next_episode_to_air") if isinstance(details.get("next_episode_to_air"), dict) else None
    last_ep = details.get("last_episode_to_air") if isinstance(details.get("last_episode_to_air"), dict) else None

    picked = None
    if isinstance(next_ep, dict):
        ad = _parse_air_date(next_ep.get("air_date"))
        if ad is not None and ad <= datetime.now(_SH_TZ).date():
            picked = next_ep
    if picked is None:
        picked = last_ep if isinstance(last_ep, dict) else None
    if not isinstance(picked, dict):
        return None, None, "TMDB 缓存缺少 last/next episode"

    try:
        season = int(picked.get("season_number") or 0)
        episode = int(picked.get("episode_number") or 0)
    except Exception:
        return None, None, "TMDB last/next episode 数据异常"
    if season <= 0 or episode <= 0:
        return None, None, "TMDB last/next episode 数据缺失"
    return season, episode, None


def missing_episode_pairs(
    pairs: set[tuple[int, int]], floor_by_season: dict[int, int] | None = None,
) -> set[tuple[int, int]]:
    """Search only interior holes unless the caller supplies an inclusive season floor."""
    bounds: dict[int, tuple[int, int]] = {}
    for sn, ep in pairs:
        first, last = bounds.get(sn, (ep, ep))
        bounds[sn] = min(first, ep), max(last, ep)
    floors = floor_by_season or {}
    return {(sn, ep) for sn, (first, last) in bounds.items()
            for ep in range(max(1, floors.get(sn, first + 1)), min(last, 2001)) if (sn, ep) not in pairs}


class EpisodeSlotMapper:
    """Resolve variety-show date tokens against the season, never against another season's calendar."""

    def __init__(self, details: dict | None):
        details = details or {}
        self.details = details
        self.counts = {int(s["season_number"]): int(s["episode_count"])
                       for s in details.get("seasons") or [] if isinstance(s, dict)
                       and str(s.get("season_number")).isdigit() and str(s.get("episode_count")).isdigit()}
        self.episodes = {}
        self.by_date: dict[tuple[int, str], int | None] = {}
        for season in details.get("seasons_full") or []:
            if not isinstance(season, dict) or not str(season.get("season_number")).isdigit():
                continue
            sn = int(season["season_number"])
            episodes = season.get("episodes") or []
            count = season.get("episode_count")
            self.counts.setdefault(sn, int(count) if str(count).isdigit() else len(episodes))
            self.episodes[sn] = episodes

    def episode(self, sn: int, ep: int | None, period: str | None = None) -> int | None:
        if ep and 10101 <= ep <= 123189 and 1 <= ep % 100 <= 89:
            period, ep = f"{ep // 100:04d}", None
        if ep:
            if not (101 <= ep <= 1231 and self.counts.get(sn, 100) < 100):
                return ep
            try:
                date(2000, ep // 100, ep % 100)
            except ValueError:
                return ep
            period = f"{ep:04d}"
        if not period:
            return None
        # Index only seasons that actually use date slots. Ambiguous dates cannot prove coverage.
        for item in self.episodes.pop(sn, ()):
            if not isinstance(item, dict) or not str(item.get("episode_number")).isdigit():
                continue
            aired = _parse_air_date(item.get("air_date"))
            if aired:
                token = aired.isoformat().replace("-", "")
                number = int(item["episode_number"])
                for key in ((sn, token), (sn, token[4:])):
                    if self.by_date.setdefault(key, number) != number:
                        self.by_date[key] = None
        return self.by_date.get((sn, str(period)))

    def from_name(self, name: str, season: int | None, episode: int | None, *, signature: dict | None = None):
        # GuessIt may have discarded the date token or already converted it to an ordinal.
        if signature is None and re.search(r"(?i)S\d{1,2}[ ._-]*EP?\d{3,6}(?!\d)", name):
            signature = library_episode_dedup.extract_episode_signature(name)
        if signature:
            if signature.get("season") is not None:
                season = signature["season"]
            if library_episode_dedup._CN_PERIOD_RE.search(name) and signature.get("episode"):
                return season, signature["episode"]
            if signature.get("period") and not signature.get("episode"):
                episode = None
            elif signature.get("episode") and 101 <= signature["episode"] <= 1231:
                episode = signature["episode"]
        if not str(season).isdigit():
            return season, episode
        ep = int(episode) if str(episode).isdigit() else None
        return int(season), self.episode(int(season), ep, (signature or {}).get("period"))


def _saved_slot_mapper(db: Session, task: Any) -> EpisodeSlotMapper:
    """Read only local metadata. Progress reconciliation must not trigger a TMDB request."""
    from app.models.tmdb_media_cache import TMDBMediaCache

    tid = getattr(task, "tmdb_id", None)
    if tid:
        payload = db.scalar(select(TMDBMediaCache.payload_json).where(
            TMDBMediaCache.media_type == "tv", TMDBMediaCache.tmdb_id == tid,
        ).order_by(TMDBMediaCache.updated_at.desc()).limit(1))
        try:
            details = json.loads(payload or "{}")
            if isinstance(details, dict):
                return EpisodeSlotMapper(details)
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid cached slot metadata tmdb_id=%s: %s", tid, exc)
    return EpisodeSlotMapper(None)


def existing_episode_pairs(library_existing_episodes: Any) -> set[tuple[int, int]]:
    existing_se: set[tuple[int, int]] = set()
    for item in (library_existing_episodes or ()):
        if isinstance(item, (list, tuple)):
            if len(item) >= 3 and str(item[0]) == "se":
                s1, s2 = str(item[1]).strip(), str(item[2]).strip()
                if s1.isdigit() and s2.isdigit():
                    existing_se.add((int(s1), int(s2)))
            elif len(item) == 2:
                s1, s2 = str(item[0]).strip(), str(item[1]).strip()
                if s1.isdigit() and s2.isdigit():
                    existing_se.add((int(s1), int(s2)))
        elif isinstance(item, str):
            m = re.search(r"S(\d+)E(\d+)", item, re.I)
            if m:
                existing_se.add((int(m.group(1)), int(m.group(2))))

    return existing_se


def collect_saved_library_pairs(db, task, preferred_accounts, tmdb_context, task_media_type):
    library_keys: set[Any] = set()
    try:
        from app.services.library_episode_dedup import collect_library_existing_episodes

        library_keys = collect_library_existing_episodes(
            db, account_name=getattr(task, "account_name", None), account_names=preferred_accounts or None,
            taskname=str(getattr(task, "taskname", "") or ""),
            tmdb_series_title=(tmdb_context.names[0] if (tmdb_context and tmdb_context.names) else None),
            tmdb_id=getattr(task, "tmdb_id", None), media_type=task_media_type,
            task_uid=getattr(task, "task_uid", None), savepath=getattr(task, "savepath", None),
        )
    except Exception as lib_q_exc:
        logger.debug("collect_library_existing_episodes for pending queue skipped: %s", lib_q_exc)
    from app.services.drama_progress_evidence import SearchCoverage

    return SearchCoverage(existing_episode_pairs(library_keys))


def resolve_saved_task_progress(
    db: Session, task: Any, *, global_words: Any = None, saved_pairs: set[tuple[int, int]] | None = None,
) -> tuple[int | None, int | None]:
    """主链预览缺失时，只取本任务正片的实际落盘记录，绝不拿搜索标题或 TMDB 已播数推断。"""
    from app.models.execution_logs_v2 import TaskExecutionFile
    from app.services.drama_episode_slot import apply_global_ep_offset_to_slot
    from app.services.task_savepath_snapshot import _is_video_name

    if str(getattr(task, "tmdb_media_type", "")).lower() == "movie":
        return None, None
    task_id = int(getattr(task, "id", 0) or 0)
    pairs = saved_pairs if saved_pairs is not None else set()
    mapper = _saved_slot_mapper(db, task)

    def add(sn: Any, ep: Any) -> bool:
        if not str(sn).isdigit() or not str(ep).isdigit() or len(str(sn)) > 3 or len(str(ep)) > 6 or int(ep) <= 0:
            return False
        mapped = mapper.episode(int(sn), int(ep))
        if mapped is None or mapped > 9999:
            return False
        pairs.add((int(sn), mapped))
        return True

    # The caller reuses this set to search for gaps, so normalize its initial library keys too.
    for sn, ep in list(pairs):
        if ep >= 101:
            pairs.discard((sn, ep))
            add(sn, ep)

    if task_id:
        from app.services.drama_progress_evidence import search_coverage

        if search_coverage(db, task, mapper, pairs):
            return max(pairs, default=(None, None))

    def add_file(name: str) -> None:
        if not name or not _is_video_name(name) or not is_whole_episode(name):
            return
        sig = library_episode_dedup.extract_episode_signature(name)
        sn, ep = mapper.from_name(name, sig["season"] if sig.get("season") is not None else 1, sig.get("episode"), signature=sig)
        if ep:
            if global_words:
                sn, ep = apply_global_ep_offset_to_slot(name, "", sn, ep, global_words=global_words)
            if sn is not None and ep and 0 < ep <= 9999:
                pairs.add((int(sn), int(ep)))

    def entries(raw: str | None) -> list:
        try:
            data = json.loads(raw or "[]")
        except (TypeError, ValueError) as exc:
            logger.debug("invalid saved episode history task_id=%s: %s", task_id, exc)
            return []
        return data if isinstance(data, list) else []

    for item in entries(getattr(task, "transferred_history_json", None)):
        if not isinstance(item, dict) or (item.get("content_variant") or "main") != "main":
            continue
        name = item.get("target_name") or item.get("origin_name") or ""
        if any(n and not is_whole_episode(n) for n in (name, item.get("origin_name"))):
            continue
        if library_episode_dedup._CN_PERIOD_RE.search(name) or not add(item.get("season"), item.get("episode")):
            add_file(name)
    if task_id > 0:
        if not pairs:
            rows = db.execute(
                select(TaskExecutionFile.target_name, TaskExecutionFile.origin_name)
                .where(TaskExecutionFile.task_id == task_id, TaskExecutionFile.status == "transferred")
                .order_by(TaskExecutionFile.id.desc()).limit(200)
            )
            for target, origin in rows:
                if not origin or is_whole_episode(origin):
                    add_file(target or origin)
    return max(pairs) if pairs else (None, None)


def resolve_saved_latest_episode_from_snapshot(
    *,
    snapshot: TaskSavepathSnapshot,
    tmdb_season: int,
    mapper: EpisodeSlotMapper | None = None,
) -> tuple[int | None, int | None, str | None]:
    name = getattr(snapshot, "saved_latest_name", None) or ""
    if name and not is_whole_episode(name):
        return None, None, "最新文件并非正片"
    try:
        saved_season = int(getattr(snapshot, "saved_latest_season", None) or 0)
    except Exception:
        saved_season = 0
    try:
        saved_episode = int(getattr(snapshot, "saved_latest_episode", None) or 0)
    except Exception:
        saved_episode = 0

    if mapper:
        saved_season, saved_episode = mapper.from_name(name, saved_season, saved_episode)
    if not saved_season or not saved_episode or saved_season <= 0 or saved_episode <= 0:
        return None, None, "快照未记录已存最新集数"
    if int(saved_season) != int(tmdb_season):
        return None, None, "当前季无匹配文件"
    return int(saved_season), int(saved_episode), None


def build_drama_update_progress(*, tmdb_details, snapshot):
    result = _whole_episode_progress(tmdb_details=tmdb_details, snapshot=snapshot)
    result.segment_evidence = snapshot_segments(snapshot)
    return result


def _whole_episode_progress(
    *,
    tmdb_details: dict[str, Any] | None,
    snapshot: TaskSavepathSnapshot | None,
) -> DramaUpdateProgressOut:
    tmdb_season, tmdb_episode, tmdb_reason = resolve_tmdb_latest_aired_episode(tmdb_details)
    if tmdb_season is None or tmdb_episode is None:
        return DramaUpdateProgressOut(
            available=False,
            slots_verified=False,
            tmdb_season=tmdb_season,
            tmdb_episode=tmdb_episode,
            snapshot_captured_at=snapshot.captured_at if snapshot is not None else None,
            reason=tmdb_reason or "TMDB 解析失败",
        )

    if snapshot is None:
        return DramaUpdateProgressOut(available=False, slots_verified=False, tmdb_season=tmdb_season,
                                      tmdb_episode=tmdb_episode, reason="无快照")

    mapper = EpisodeSlotMapper(tmdb_details)
    slots = snapshot_episode_pairs(snapshot, mapper=mapper)
    saved_season, saved_episode, saved_reason = resolve_saved_latest_episode_from_snapshot(
        snapshot=snapshot,
        tmdb_season=int(tmdb_season),
        mapper=mapper,
    )

    season_slots = {ep for sn, ep in slots if sn == tmdb_season}
    if season_slots:
        saved_season, saved_episode, saved_reason = tmdb_season, max(season_slots), None
    if saved_season is None or saved_episode is None:
        return DramaUpdateProgressOut(
            available=False,
            slots_verified=False,
            tmdb_season=tmdb_season,
            tmdb_episode=tmdb_episode,
            saved_season=saved_season,
            saved_episode=saved_episode,
            snapshot_captured_at=snapshot.captured_at,
            reason=saved_reason or "快照解析失败",
        )

    gap = max(0, int(tmdb_episode) - int(saved_episode))
    stop = min(tmdb_episode, 2000) + 1
    if season_slots:
        missing = [n for n in range(1, stop) if n not in season_slots]
        behind = max(len(missing), gap)
    else:
        # 旧快照可能只记录了本季最新集，无法据此推断之前的缺集。
        missing = list(range(int(saved_episode) + 1, stop)) if gap > 0 else []
        behind = gap
    is_latest = behind == 0
    return DramaUpdateProgressOut(
        available=True,
        slots_verified=bool(season_slots),
        tmdb_season=tmdb_season,
        tmdb_episode=tmdb_episode,
        saved_season=saved_season,
        saved_episode=saved_episode,
        behind_episodes=behind,
        is_latest=is_latest,
        missing_episodes=missing,
        snapshot_captured_at=snapshot.captured_at,
        reason=saved_reason,
    )


def load_library_video_cache_rows(db: Session) -> tuple[list[tuple[int, str, str]], dict[str, int]]:
    """一次性批量加载 lsdir 视频缓存与账号名映射，供追剧进度汇总复用（避免 N+1 查询）。"""
    acc_id_by_name: dict[str, int] = {}
    for aid, name in db.execute(select(DriveAccount.id, DriveAccount.name)).all():
        if name:
            acc_id_by_name[str(name).strip()] = int(aid)
    rows = db.execute(
        select(
            DriveAccountLsdirCache.account_id,
            DriveAccountLsdirCache.full_path,
            DriveAccountLsdirCache.name,
        ).where(DriveAccountLsdirCache.is_dir.is_(False))
    ).all()
    video_rows: list[tuple[int, str, str]] = []
    for aid, fp, fn in rows:
        full_p = str(fp or "")
        fname = str(fn or posixpath.basename(full_p))
        ext = os.path.splitext(fname)[1].lower()
        if ext in library_episode_dedup._VIDEO_EXTS:
            video_rows.append((int(aid), full_p, fname))
    return video_rows, acc_id_by_name


def load_library_video_cache_rows_for_tasks(
    db: Session,
    tasks: list[Any],
    tmdb_payload_map: dict[Any, Any] | None = None,
) -> tuple[list[tuple[int, str, str]], dict[str, int]]:
    """Only task-scoped video rows, deduplicated across overlapping paths."""
    rows, accounts, _ = cold_rows(db, tasks, _linked_target_accounts(db, tasks), tmdb_payload_map)
    return list(dict.fromkeys(row for group in rows.values() for row in group)), accounts


def resolve_tasks_library_progress_batch(
    db: Session,
    tasks: list[Any],
    tmdb_payload_map: dict[Any, Any] | None = None,
    extra_by_task_id: dict[int, dict[str, Any]] | None = None,
    *,
    orders: dict | None = None,
    batch_context=None,
) -> dict[int, dict[str, Any]]:
    """v2.66.0: 优先单条 `IN (...)` 查物化索引 `drama_episode_progress_index`，仅对未物化冷任务回退 lsdir_cache。"""
    from app.services.drama_progress_index import (
        compute_progress_summary_from_index_rows,
        query_drama_episode_progress_batch,
    )

    if not tasks:
        return {}
    task_ids = [int(getattr(t, "id", 0) or 0) for t in tasks if int(getattr(t, "id", 0) or 0) > 0]
    from app.services.canonical_episode_slot import slot_counts
    from app.services.drama_progress_evidence import ProgressBatch
    from app.services.drama_cross_progress import filter_sources

    if orders is None:
        orders = _progress_orders(db, tasks)
    extra_by_task_id = {it.id: (extra_by_task_id or {}).get(it.id, _parse_task_extra_dict(it)) for it in tasks}
    batch = ProgressBatch(db, tasks, context=batch_context)
    cutover = batch.slots
    indexed_map = query_drama_episode_progress_batch(db, [tid for tid in task_ids if tid not in cutover])
    filter_sources(db, tasks, {}, indexed_map)
    batch.legacy = indexed_map
    task_payloads = {}

    out: dict[int, dict[str, Any]] = {}
    cold_tasks: list[Any] = []
    for it in tasks:
        tid = int(getattr(it, "id", 0) or 0)
        tmdb_payload = task_payload(it, tmdb_payload_map)
        extra = (extra_by_task_id or {}).get(tid) or {}
        order = orders.get(tid)
        if order and order.group_id and not order.error:
            tmdb_payload = order.details(tmdb_payload)
        task_payloads[tid] = tmdb_payload
        idx_rows = cutover.get(tid, indexed_map.get(tid))
        if idx_rows is not None:
            out[tid] = compute_progress_summary_from_index_rows(
                task=it,
                tmdb_payload=tmdb_payload if isinstance(tmdb_payload, dict) else None,
                extra=extra,
                rows=idx_rows,
            )
            stamps = [r.updated_at for r in idx_rows if getattr(r, "updated_at", None)]
            from app.services.drama_variety import segment_evidence
            out[tid]["segment_evidence"] = segment_evidence(
                (r.full_path.rsplit("/", 1)[-1], [r.full_path.rpartition("/")[0]])
                for r in idx_rows if getattr(r, "full_path", None))
            out[tid]["library_updated_at"] = max(stamps).isoformat() if stamps else None
            if tid in cutover:
                counts = slot_counts(idx_rows)
                out[tid].update(counts, saved_files_count=counts["physical_files"], slots_verified=True)
            else:
                out[tid]["slots_verified"] = False
        else:
            cold_tasks.append(it)

    if cold_tasks:
        targets = _linked_target_accounts(db, cold_tasks)
        timestamps = {}
        scoped_rows, acc_id_by_name, _ = cold_rows(db, cold_tasks, targets, tmdb_payload_map, timestamps=timestamps)
        norm_fp_cache: dict[str, str] = {}
        for it in cold_tasks:
            tid = int(getattr(it, "id", 0) or 0)
            tmdb_payload = task_payloads[tid]
            extra = (extra_by_task_id or {}).get(tid) or {}
            out[tid] = compute_task_library_progress(
                task=it,
                tmdb_payload=tmdb_payload if isinstance(tmdb_payload, dict) else None,
                extra=extra,
                video_rows=scoped_rows.get(id(it), []),
                acc_id_by_name=acc_id_by_name,
                norm_fp_cache=norm_fp_cache,
                linked_targets=targets.get(getattr(it, "task_uid", None), set()), timestamps=timestamps,
            )
            out[tid]["slots_verified"] = False
    for tid, order in orders.items():
        if tid not in out:
            continue
        if order.error:
            out[tid].update(total_source=order.error, slots_verified=False)
        elif order.group_id:
            _group_counts(out[tid], task_payloads[tid], (extra_by_task_id or {}).get(tid) or {})
            out[tid]["_group_details"] = order.details(None)
    for it in tasks:
        tid = it.id
        batch.enrich(it, out[tid], task_payloads[tid], extra_by_task_id[tid],
                     order_error=bool(tid in orders and orders[tid].error))
    return out


def _group_counts(result, details, extra):
    target = extra["target_season"] if extra.get("target_season") is not None else extra.get("season")
    expected = {(s["season_number"], ep["episode_number"]) for s in details["seasons_full"]
                if s["season_number"] > 0 and (not target or str(target) == str(s["season_number"])) for ep in s["episodes"]}
    saved = expected.intersection(tuple(pair) for pair in result.get("saved_season_episodes", []))
    missing = sorted(expected - saved)
    active = int(result["active_season"]) if result.get("active_season") is not None else 1
    result.update(total_source="episode_group", total_episodes=len(expected), saved_episodes=len(saved),
                  saved_season_episodes=[list(p) for p in sorted(saved)],
                  missing_season_episodes=[list(p) for p in missing],
                  missing_episodes=[n for sn, n in missing if sn == active][:200],
                  saved_episode_numbers=sorted(n for sn, n in saved if sn == active),
                  progress_percent=round(100 * len(saved) / len(expected)) if expected else None)
    return result


def _linked_target_accounts(db, tasks) -> dict[str, set[tuple[int, str | None]]]:
    from app.models.sync_task import SyncTask
    from app.models.sync_task_drama_link import SyncTaskDramaLink

    uids = [task.task_uid for task in tasks if getattr(task, "task_uid", None) and getattr(task, "account_name", None)]
    targets: dict[str, set[tuple[int, str | None]]] = {}
    if uids:
        rows = db.execute(select(SyncTaskDramaLink.task_uid, SyncTask.target_account_id, SyncTask.target_path)
                          .join(SyncTask, SyncTaskDramaLink.sync_task_uid == SyncTask.uid)
                          .where(SyncTaskDramaLink.task_uid.in_(uids), SyncTask.target_account_id > 0))
        for uid, aid, path in rows:
            targets.setdefault(uid, set()).add((aid, path_anchor(path)))
    return targets


def _match_library_files(task, tmdb_payload, video_rows, acc_id_by_name, norm_fp_cache, linked_targets=None):
    # 构造该任务对应的作品匹配词
    work_tokens: list[str] = []
    savepath = path_anchor(getattr(task, "savepath", None))
    for raw_name in title_candidates(task, tmdb_payload, savepath):
        tok = library_episode_dedup._norm_title(raw_name)
        if tok and len(tok) >= 2 and tok not in work_tokens:
            work_tokens.append(tok)

    # 跨盘删源后仅允许关联同步任务的目标盘补齐进度。
    bound_acc_name = str(getattr(task, "account_name", "") or "").strip()
    bound_acc_id = acc_id_by_name.get(bound_acc_name) if bound_acc_name else None

    if bound_acc_id is not None and linked_targets is None and hasattr(task, "_sa_instance_state"):
        from sqlalchemy.orm import object_session

        db = object_session(task)
        if db is not None:
            linked_targets = _linked_target_accounts(db, [task]).get(task.task_uid)
    target_paths = {}
    for target, path in linked_targets or ():
        target_paths.setdefault(target, []).append(path)
    matched = []
    for aid, fp, fn in video_rows:
        if bound_acc_id is not None and aid != bound_acc_id and aid not in target_paths:
            continue
        source_match = bound_acc_id in (None, aid) and savepath and (fp == savepath or fp.startswith(f"{savepath}/"))
        if source_match or any(p and fp.startswith(p + "/") for p in target_paths.get(aid, ())):
            matched.append((fp, fn))
            continue
        if aid != bound_acc_id and aid in target_paths and None not in target_paths[aid]:
            continue
        if not work_tokens:
            continue
        norm_p = norm_fp_cache.get(fp) if norm_fp_cache is not None else None
        if norm_p is None:
            norm_p = library_episode_dedup._norm_title(fp)
            if norm_fp_cache is not None:
                norm_fp_cache[fp] = norm_p
        if norm_p and any(tok in norm_p for tok in work_tokens):
            matched.append((fp, fn))
    return matched


def compute_task_library_progress(
    *,
    task: Any,
    tmdb_payload: dict[str, Any] | None,
    extra: dict[str, Any] | None,
    video_rows: list[tuple[int, str, str]],
    acc_id_by_name: dict[str, int],
    norm_fp_cache: dict[str, str] | None = None,
    linked_targets: set[tuple[int, str | None]] | None = None,
    timestamps: dict | None = None,
) -> dict[str, Any]:
    """F-045: 从真实媒体库缓存计算任务的已入库集数、集号清单、版本计数、总集数来源与缺集明细。"""
    ext_cfg = extra if isinstance(extra, dict) else {}
    raw_mt = str(getattr(task, "tmdb_media_type", "") or ext_cfg.get("media_type") or "").strip().lower()
    if not raw_mt and isinstance(tmdb_payload, dict):
        if tmdb_payload.get("number_of_episodes") is not None or tmdb_payload.get("seasons") is not None:
            raw_mt = "tv"
        elif tmdb_payload.get("title") and not tmdb_payload.get("name"):
            raw_mt = "movie"
    is_series = raw_mt != "movie"

    matched_files = _match_library_files(task, tmdb_payload, video_rows, acc_id_by_name, norm_fp_cache, linked_targets)

    matched_paths = {fp for fp, _ in matched_files}
    stamps = [timestamps[aid, fp] for aid, fp, _ in video_rows
              if timestamps and fp in matched_paths and timestamps.get((aid, fp))]
    updated_at = max(stamps).isoformat() if stamps else None

    # 电影任务单独口径：不显示剧集百分比
    if not is_series:
        from app.services.drama_gap_fill_library import matches_library_work

        saved_movies = len(matched_files)
        account_id = acc_id_by_name.get(str(getattr(task, "account_name", "") or "").strip())
        tagged = any(aid == account_id and fp in matched_paths and matches_library_work(task, fp, require_tmdb=True)
                     for aid, fp, _ in video_rows)
        return {
            "is_series": False,
            "media_type": "movie",
            "saved_episodes": saved_movies,
            "saved_files_count": saved_movies, "library_updated_at": updated_at, "_movie_tagged": tagged,
            "saved_episode_numbers": [],
            "missing_episodes": [],
            "variant_counts": {},
            "total_episodes": 0,
            "total_source": "movie",
            "progress_percent": None,
        }

    # 剧集 / 综艺：用 extract_episode_signature 精确统计 (season, episode) 二元组与各版本计数（v2.61.3 WP-2.4 #5 防多季集号拍平）
    main_eps: set[tuple[int, int]] = set()
    mapper = EpisodeSlotMapper(tmdb_payload)
    variant_keys: dict[str, set[tuple[Any, ...]]] = {}

    for fp, fn in matched_files:
        sig = library_episode_dedup.extract_episode_signature(fn, full_path=fp)
        sn, ep = mapper.from_name(fn, sig["season"] if sig.get("season") is not None else 1, sig.get("episode"), signature=sig)
        period = sig.get("period")
        ver = str(sig.get("version") or "").strip()

        if ep and ep > 0 and sn > 0 and not ver and is_whole_episode(fn):
            main_eps.add((sn, ep))

        if ver:
            vset = variant_keys.setdefault(ver, set())
            if ep is not None and int(ep) > 0:
                vset.add(("se", sn, int(ep)))
            elif period:
                vset.add(("period", str(period)))
            else:
                vset.add(("file", fp))

    from app.services.drama_variety import segment_evidence
    effective_se = sorted(main_eps)

    # 若任务显式限定目标季号，仅统计目标季；否则保留全量 (season, ep) 并按活跃季计算当前季集号列表
    target_season_raw = ext_cfg.get("target_season")
    if target_season_raw is None:
        target_season_raw = ext_cfg.get("season")
    target_season: int | None = None
    if isinstance(target_season_raw, (int, float)) and not isinstance(target_season_raw, bool) and int(target_season_raw) > 0:
        target_season = int(target_season_raw)
    elif isinstance(target_season_raw, str) and target_season_raw.strip().isdigit() and int(target_season_raw.strip()) > 0:
        target_season = int(target_season_raw.strip())

    tmdb_latest_season: int | None = None
    aired_ep = 0
    if isinstance(tmdb_payload, dict):
        t_sn, t_ep, _err = resolve_tmdb_latest_aired_episode(tmdb_payload)
        if t_sn is not None and int(t_sn) > 0:
            tmdb_latest_season = int(t_sn)
        if t_ep is not None and int(t_ep) > 0:
            aired_ep = int(t_ep)

    if target_season is not None:
        scoped_se = [(sn, ep) for sn, ep in effective_se if sn == target_season]
        active_season = target_season
    else:
        scoped_se = effective_se
        seasons_present = sorted({sn for sn, _ in effective_se})
        if tmdb_latest_season is not None:
            active_season = tmdb_latest_season
        elif seasons_present:
            active_season = seasons_present[-1]
        else:
            active_season = 1

    saved_by_season: dict[int, list[int]] = {}
    for sn, ep in scoped_se:
        saved_by_season.setdefault(sn, []).append(ep)
    for sn in list(saved_by_season.keys()):
        saved_by_season[sn] = sorted(set(saved_by_season[sn]))

    saved_eps_count = len(scoped_se)
    effective_eps = list(saved_by_season.get(active_season, []))
    variant_counts = {k: len(v) for k, v in sorted(variant_keys.items())}

    # 总集数：目标季存在时优先取该季 episode_count，否则取 TMDB 权威 number_of_episodes
    total_eps = 0
    total_source = "unknown"
    if isinstance(tmdb_payload, dict):
        if target_season is not None and isinstance(tmdb_payload.get("seasons"), list):
            for s_item in tmdb_payload.get("seasons") or []:
                if isinstance(s_item, dict) and int(s_item.get("season_number") or 0) == target_season:
                    ep_cnt = int(s_item.get("episode_count") or 0)
                    if ep_cnt > 0:
                        total_eps = ep_cnt
                        total_source = "tmdb_season"
                        break
        if total_eps <= 0 and int(tmdb_payload.get("number_of_episodes") or 0) > 0:
            total_eps = int(tmdb_payload.get("number_of_episodes") or 0)
            total_source = "tmdb"
    if total_eps <= 0 and isinstance(ext_cfg.get("total_episodes"), (int, float)) and int(ext_cfg["total_episodes"]) > 0:
        total_eps = int(ext_cfg["total_episodes"])
        total_source = "extra"

    # 展示缺集上限为 200，自动派发使用完整已播坐标。
    active_aired_ep = aired_ep if (tmdb_latest_season is None or tmdb_latest_season == active_season) else 0
    saved_max = effective_eps[-1] if effective_eps else 0
    upper = max(saved_max, active_aired_ep)
    saved_set = set(effective_eps)
    floor = _episode_floor(ext_cfg, active_season)
    missing_episodes = [n for n in range(floor, min(upper, 2000) + 1) if n not in saved_set][:200] if floor else []

    progress_percent = min(100, int(round((saved_eps_count / total_eps) * 100))) if total_eps > 0 else None

    result = {
        "is_series": True,
        "media_type": "tv",
        "saved_episodes": saved_eps_count,
        "saved_files_count": len(matched_files),
        "library_updated_at": updated_at,
        "segment_evidence": segment_evidence((fn, [fp.rpartition("/")[0]]) for fp, fn in matched_files),
        "saved_episode_numbers": effective_eps,
        "saved_season_episodes": [[sn, ep] for sn, ep in scoped_se],
        "saved_by_season": {str(sn): eps for sn, eps in sorted(saved_by_season.items())},
        "active_season": active_season,
        "missing_episodes": missing_episodes,
        "variant_counts": variant_counts,
        "total_episodes": total_eps,
        "total_source": total_source,
        "progress_percent": progress_percent,
    }
    if (tmdb_payload or {}).get("episode_group_id") and tmdb_payload.get("seasons_full"):
        return _group_counts(result, tmdb_payload, ext_cfg)
    return result


def apply_library_fallback(
    progress: DramaUpdateProgressOut,
    *,
    library: dict | None = None,
    library_episode_numbers: list[int] | None,
    library_season_episodes: list[tuple[int, int]] | list[list[int]] | None = None,
) -> DramaUpdateProgressOut:
    """合并转存目录与媒体库的正片集号，整理移走的文件仍计入进度。

    v2.61.3 (WP-2.4 #5): 传入 library_season_episodes 时严格按 progress.tmdb_season 过滤，
    严禁把 S01 已存集号误当成 S02 已存集号触发完结误删。
    """
    if library and library.get("is_series", True) and library.get("progress_evidence"):
        from app.services.drama_progress_evidence import merged_progress

        return merged_progress(progress, library)
    authoritative = bool(library and library.get("slots_verified"))
    if authoritative and not (progress.available and progress.slots_verified):
        # F-11a: 仅对未核验旧快照清零重置；若 TaskSavepathSnapshot 已核验有效正片集号，必须保留快照与媒体库并集，防 Emby/V2 落后或 completed_empty 引发误报缺集
        progress = DramaUpdateProgressOut(available=False, slots_verified=True, segment_evidence=progress.segment_evidence,
                                          snapshot_captured_at=progress.snapshot_captured_at, tmdb_season=progress.tmdb_season,
                                          tmdb_episode=progress.tmdb_episode, reason="当前没有已核验正片")
    if progress.available and progress.slots_verified and not progress.missing_episodes:
        return progress
    if progress.tmdb_episode is None:
        return progress
    if library_season_episodes is not None and progress.tmdb_season is not None:
        target_sn = int(progress.tmdb_season)
        pairs = [
            (int(pair[0]), int(pair[1]))
            for pair in library_season_episodes
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
            and pair[0] is not None and int(pair[1] or 0) > 0
        ]
        eps = [ep for sn, ep in pairs if sn == target_sn]
        if not eps and pairs and not progress.available:
            other_sn, other_ep = max(pairs)
            return progress.model_copy(update={
                "reason": f"媒体库已有 S{other_sn:02d}E{other_ep:02d}，当前季 S{target_sn:02d} 暂未入库",
            })
    else:
        eps = [int(n) for n in (library_episode_numbers or []) if int(n or 0) > 0]
    if not eps:
        return progress
    # 综艺「每文件一集」下库内集号会多于 TMDB 已播期数，按已播期数封顶避免显示「已存 E36 / 最新 E12」
    saved = set(eps)
    verified = progress.available and progress.slots_verified
    snapshot_latest = (progress.saved_episode or 0) if verified else 0
    latest_saved = min(max(max(saved), snapshot_latest), progress.tmdb_episode)
    # A legacy maximum gives no evidence about the complement of the library slots.
    gaps = progress.missing_episodes if verified else range(1, min(progress.tmdb_episode, 2000) + 1)
    missing = [n for n in gaps if n not in saved]
    lag = progress.tmdb_episode - latest_saved
    # Library-only views report distance to the latest airing until the finale is present.
    behind = max(len(missing), lag) if progress.available else (lag or len(missing))
    return DramaUpdateProgressOut(
        available=True,
        slots_verified=progress.slots_verified, segment_evidence=progress.segment_evidence,
        tmdb_season=progress.tmdb_season,
        tmdb_episode=progress.tmdb_episode,
        saved_season=progress.tmdb_season,
        saved_episode=latest_saved,
        behind_episodes=behind,
        is_latest=behind == 0,
        missing_episodes=missing,
        snapshot_captured_at=progress.snapshot_captured_at,
        reason="已合并转存目录快照与媒体库缓存" if progress.available else "已存集数取自媒体库缓存（转存目录快照为空）",
    )


def unresolved_library_gaps(library: dict, progress: DramaUpdateProgressOut, *, floor: int = 1) -> bool:
    """Only the matching season's aired slots can be proven by the snapshot."""
    summary = library.get("progress_evidence", {})
    if not summary.get("display_only") and summary.get("state") in {"unknown", "conflict", "anchor_pending", "retired_empty"}:
        return True
    if library.get("missing_season_episodes"):
        return True
    gaps = [ep for ep in library.get("missing_episodes") or [] if ep >= floor]
    season = library["active_season"] if library.get("active_season") is not None else progress.tmdb_season
    if not progress.slots_verified and (progress.tmdb_episode or 0) > 1:
        if gaps or season != progress.tmdb_season:
            return True
        pairs = library.get("saved_season_episodes")
        saved = ({ep for sn, ep in pairs if sn == season} if pairs is not None
                 else set(library.get("saved_episode_numbers") or []))
        return any(n not in saved for n in range(floor, progress.tmdb_episode + 1))
    if not progress.available or season != progress.tmdb_season:
        return bool(gaps)
    return any(ep > progress.tmdb_episode or ep in progress.missing_episodes for ep in gaps)


def _scoped_extra(extra, library):
    pair = library.get("anchor_pair")
    if pair and library.get("progress_evidence", {}).get("anchor_state") == "verified":
        from app.services.drama_migration_contracts import AnchorDecision

        return dict(extra, _verified_anchor=AnchorDecision("verified", pair=pair))
    return extra


def _earlier_seasons_complete(details, snapshot, library, extra, active):
    if active <= 1:
        return True
    today = datetime.now(_SH_TZ).date()
    saved = existing_episode_pairs(library.get("saved_season_episodes"))
    if snapshot:
        saved.update(snapshot_episode_pairs(snapshot, mapper=EpisodeSlotMapper(details)))
    seasons = {int(s["season_number"]): s for s in details.get("seasons") or []
               if isinstance(s, dict) and str(s.get("season_number")).isdigit()}
    for season in details.get("seasons_full") or []:
        if isinstance(season, dict) and str(season.get("season_number")).isdigit():
            sn = int(season["season_number"])
            seasons[sn] = {**seasons.get(sn, {}), **season}
    for sn, season in seasons.items():
        floor = _episode_floor(extra, sn)
        if floor is None or sn >= active:
            continue
        episodes = season.get("episodes")
        if episodes:
            for ep in episodes:
                aired = _parse_air_date(ep.get("air_date"))
                number = int(ep.get("episode_number") or 0)
                if aired and aired <= today and number >= floor and (sn, number) not in saved:
                    return False
        elif (_parse_air_date(season.get("air_date")) or today) <= today:
            # A failed season fetch cannot prove completion from the latest season alone.
            count = int(season.get("episode_count") or 0)
            if any((sn, n) not in saved for n in range(floor, count + 1)):
                return False
    return True


def series_coverage_complete(progress, *, details, snapshot, library, extra) -> bool:
    """Shared coverage test for task views and destructive completion decisions."""
    if library.get("completion_blocked") or library.get("slots_verified") is False:
        return False
    extra = _scoped_extra(extra, library)
    if library.get("slots_verified"):
        snapshot = None
    if str(library.get("total_source")).startswith(("upstream_unavailable", "needs_confirm")):
        return False
    if library.get("total_source") == "episode_group":
        total = int(library.get("total_episodes") or 0)
        saved = existing_episode_pairs(library.get("saved_season_episodes"))
        missing = existing_episode_pairs(library.get("_group_missing", library.get("missing_season_episodes")))
        expected = saved | missing
        active, _, _ = resolve_tmdb_latest_aired_episode(details)
        if not active or not total or len(expected) != total:
            return False
        if snapshot:
            saved.update(snapshot_episode_pairs(snapshot, mapper=EpisodeSlotMapper(details)))
        required = {(sn, ep) for sn, ep in expected
                    if (floor := _episode_floor(extra, sn)) is not None and ep >= floor}
        return bool(required and required <= saved)
    if not progress or not progress.available or not progress.tmdb_season or not progress.tmdb_episode:
        return False
    floor = _episode_floor(extra, progress.tmdb_season)
    if floor is None or floor > progress.tmdb_episode or (progress.saved_episode or 0) < progress.tmdb_episode:
        return False
    if floor == 1 and not progress.is_latest:
        return False
    if library.get("slots_verified"):
        # 完结自动删任务路径严格要求媒体库已核验槽位独立覆盖全集（不借用未入库快照放行删任务）
        lib_gaps = [ep for ep in (library.get("missing_episodes") or []) if ep >= floor]
        if lib_gaps:
            return False
        lib_pairs = library.get("saved_season_episodes")
        if lib_pairs is not None:
            lib_saved = {int(ep) for sn, ep in lib_pairs if int(sn) == int(progress.tmdb_season)}
        else:
            lib_saved = {int(ep) for ep in (library.get("saved_episode_numbers") or [])}
        if any(n not in lib_saved for n in range(floor, int(progress.tmdb_episode) + 1)):
            return False
    if any(ep >= floor for ep in progress.missing_episodes) or unresolved_library_gaps(library, progress, floor=floor):
        return False
    return _earlier_seasons_complete(details or {}, snapshot, library, extra, progress.tmdb_season)


def is_auto_delete_on_complete_enabled(task: Any) -> bool:
    """检查追剧任务是否开启「订阅完成后自动删除追剧任务」开关。"""
    if str(getattr(task, "task_type", "") or "").strip().lower() != "drama":
        return False
    extra = _parse_task_extra_dict(task)
    return bool(extra.get("auto_delete_on_complete"))


def season_completion_blocker(library, details, extra, *, for_write=True) -> str:
    """自动删除不能用最新一季的缺集列表或跨季合计代替逐季核验。"""
    extra = _scoped_extra(extra, library)
    if library.get("total_source") == "episode_group":
        # 剧集组使用组内权威集号，不能从普通分季数或最大集号推断。
        return "" if series_coverage_complete(None, details=details, snapshot=None, library=library,
                                               extra=extra) else "剧集组仍有缺集或无法核实，已保留任务"
    pairs = existing_episode_pairs(library.get("saved_season_episodes"))
    pairs.update(existing_episode_pairs(
        (sn, ep) for sn, episodes in (library.get("saved_by_season") or {}).items() for ep in episodes
    ))
    saved: dict[int, set[int]] = {}
    for sn, ep in pairs:
        floor = _episode_floor(extra, sn)
        if floor is not None and ep >= floor:
            saved.setdefault(sn, set()).add(ep)
    for sn, episodes in saved.items():
        if len(episodes) != max(episodes) - _episode_floor(extra, sn) + 1:
            return f"第 {sn} 季仍有缺集，已保留任务"

    counts = {}
    catalog = {}
    today = datetime.now(_SH_TZ).date()
    for key in ("seasons", "seasons_full"):
        for season in (details or {}).get(key) or []:
            if not isinstance(season, dict):
                continue
            sn = int(season.get("season_number") or 0)
            if _episode_floor(extra, sn) is None:
                continue
            count = int(season.get("episode_count") or 0)
            episodes = season.get("episodes") or []
            total = max(counts.get(sn, 0), count)
            numbers = [int(ep.get("episode_number") or 0) for ep in episodes
                       if (_parse_air_date(ep.get("air_date")) or today) <= today]
            if episodes and len(episodes) >= total:
                # 只读进度区分「已编目」与「已播」。不把未来集当作已保存或用于停追/删除。
                if not for_write and len(episodes) == total and {
                    int(ep.get("episode_number") or 0) for ep in episodes
                } == set(range(1, total + 1)):
                    catalog[sn] = total
                total = max(numbers, default=0)
            counts[sn] = total
    seasons = set(saved) | set(counts)
    details = details or {}
    latest, _, _ = resolve_tmdb_latest_aired_episode(details)
    try:
        upper = max(int(details.get("number_of_seasons") or 0), latest or 0, max(seasons, default=0),
                    int(extra["target_season"] if extra.get("target_season") is not None else extra.get("season") or 0))
    except (TypeError, ValueError):
        return "分季信息异常，已保留任务"
    if upper > 10000:
        return "分季信息异常，已保留任务"
    if upper > 1:
        seasons.update(sn for sn in range(1, upper + 1) if _episode_floor(extra, sn) is not None)
        for sn in sorted(seasons):
            total = counts.get(sn, 0)
            if not total:
                return "多季剧集缺少明确的分季总集数，已保留任务"
            if total >= _episode_floor(extra, sn) and max(saved.get(sn, ()), default=0) < total:
                return f"第 {sn} 季尚未集齐，已保留任务"
    try:
        declared_eps = int(details.get("number_of_episodes") or 0)
    except (TypeError, ValueError):
        declared_eps = 0
    if declared_eps > 0 and not any(
        extra.get(k) for k in ("target_season", "season", "only_after_season", "only_after_episode")
    ):
        known_season_eps = sum(max(v, catalog.get(sn, 0)) if sn < upper else v
                               for sn, v in counts.items() if v > 0)
        saved_total_eps = sum(len(v) for v in saved.values())
        if known_season_eps < declared_eps and saved_total_eps < declared_eps:
            return "剧集总集数元数据不完整，已保留任务"
    return ""


def evaluate_drama_task_completed(
    db: Session,
    task: Any,
    *,
    execution: Any = None,
    prefetched_lib_prog: dict[str, Any] | None = None,
    for_write: bool = False,
) -> tuple[bool, str]:
    """保留只读订阅状态兼容性。删停操作还须核验正式路由、起始边界和独立入库凭据。"""
    if str(getattr(task, "task_type", "") or "").strip().lower() != "drama":
        return False, "非追剧任务"

    if execution is not None:
        exec_status = str(getattr(execution, "status", "") or "").strip().lower()
        if exec_status != "success":
            return False, f"执行状态为 {exec_status or 'unknown'}，不触发自动删除"

    extra = _parse_task_extra_dict(task)
    media_type = str(getattr(task, "tmdb_media_type", "") or extra.get("media_type") or "").strip().lower()
    tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    # 读取 TMDB 缓存详情（如有）
    tmdb_detail: dict[str, Any] | None = None
    if tmdb_id > 0 and media_type in {"tv", "movie"}:
        try:
            from app.services.tmdb_cache import get_tmdb_detail_cached

            _cfg, detail_obj, _uw, _ew, _row = get_tmdb_detail_cached(db, media_type=media_type, tmdb_id=tmdb_id)
            if isinstance(detail_obj, dict):
                tmdb_detail = detail_obj
        except Exception as tmdb_exc:
            logger.debug("evaluate_drama_task_completed load tmdb detail failed: %s", tmdb_exc)

    if prefetched_lib_prog is not None and not for_write:
        lib_prog = prefetched_lib_prog
    else:
        tid_key = int(getattr(task, "id", 0) or 0)
        tmdb_map = {(media_type or "tv", tmdb_id): tmdb_detail} if (tmdb_id > 0 and isinstance(tmdb_detail, dict)) else {}
        batch_prog = resolve_tasks_library_progress_batch(
            db,
            [task],
            tmdb_payload_map=tmdb_map,
            extra_by_task_id={tid_key: extra} if tid_key > 0 else {},
        )
        lib_prog = batch_prog.get(tid_key) or compute_task_library_progress(
            task=task, tmdb_payload=tmdb_detail, extra=extra, video_rows=[], acc_id_by_name={},
        )

    if for_write and lib_prog.get("_confirmed_binding") != (
            task.task_uid, task.tmdb_id, task.account_name, task.savepath):
        return False, "未取得当前任务的独立入库证明，已保留任务"
    if lib_prog.get("completion_blocked"):
        return False, "进度或起始范围待核验，已保留任务"
    if for_write or execution is not None:
        from app.services.drama_progress_evidence import completion_blocker

        reason = completion_blocker(db, task, lib_prog, extra, media_type)
        if reason:
            return False, reason
    if lib_prog.get("is_series", True) and media_type != "movie":
        if not lib_prog.get("slots_verified") or not lib_prog.get("saved_episodes"):
            return False, "集数尚未核验或暂无已核验正片，继续追更"

    if media_type == "movie" or not lib_prog.get("is_series", True):
        if lib_prog.get("progress_evidence", {}).get("auto_delete_allowed"):
            return True, "电影已核验入库"
        return False, "电影尚未取得独立入库证明"

    extra = _scoped_extra(extra, lib_prog)
    blocker = season_completion_blocker(lib_prog, lib_prog.get("_group_details") or tmdb_detail, extra,
                                        for_write=for_write or execution is not None)
    if blocker:
        return False, blocker
    tmdb_status = str((tmdb_detail or {}).get("status") or "").strip().lower()
    is_ended = (tmdb_status in {"ended", "canceled"}) or bool(extra.get("ended"))
    saved_ep_nums = [int(n) for n in (lib_prog.get("saved_episode_numbers") or []) if int(n or 0) > 0]
    total_eps = int(lib_prog.get("total_episodes") or 0)
    saved_eps = int(lib_prog.get("saved_episodes") or 0)
    missing_eps = list(lib_prog.get("missing_episodes") or [])

    if not tmdb_id and (missing_eps or lib_prog.get("missing_season_episodes")):
        return False, "剧集仍有缺集，继续追更"

    if tmdb_id > 0:
        if not is_ended:
            return False, f"TMDB 剧集尚未完结（status={tmdb_status or 'unknown'}）"
        if str(lib_prog.get("total_source")).startswith(("upstream_unavailable", "needs_confirm")):
            return False, lib_prog["total_source"]
        if lib_prog.get("total_source") == "episode_group":
            complete = series_coverage_complete(None, details=lib_prog.get("_group_details"), snapshot=None,
                                                library=lib_prog, extra=extra)
            return complete, f"剧集组已存 {saved_eps}/{total_eps} 集"
        progress = build_drama_update_progress(tmdb_details=tmdb_detail, snapshot=None)
        saved_se_pairs = lib_prog.get("saved_season_episodes")
        if saved_se_pairs or saved_ep_nums:
            progress = apply_library_fallback(
                progress,
                library=lib_prog,
                library_episode_numbers=saved_ep_nums,
                library_season_episodes=saved_se_pairs if isinstance(saved_se_pairs, list) else None,
            )
        if series_coverage_complete(progress, details=tmdb_detail, snapshot=None, library=lib_prog, extra=extra):
            sn = int(progress.saved_season if progress.saved_season is not None else 1)
            ep = int(progress.saved_episode or 0)
            return True, f"剧集已完结且已追至最新 S{sn:02d}E{ep:02d}"
        if progress.tmdb_episode or unresolved_library_gaps(lib_prog, progress):
            return False, "剧集仍有缺集或无法核实，继续追更"
        if total_eps > 0 and saved_eps >= total_eps and not missing_eps:
            return True, f"剧集已完结且已集齐全部 {saved_eps}/{total_eps} 集"
        return False, f"剧集虽已完结但尚未集齐全部集数（{progress.reason or f'已存 {saved_eps}/{total_eps}'}）"

    # 未关联 TMDB 时：仅在用户显式设置了总集数且已全部集齐时才允许自动删除
    if total_eps > 0 and saved_eps >= total_eps and not missing_eps:
        return True, f"已集齐设定的全部 {saved_eps}/{total_eps} 集"
    return False, "未关联 TMDB 且未达设定总集数，暂不自动删除"


def maybe_auto_delete_completed_drama_task(
    db: Session,
    task_id: int,
    *,
    execution: Any = None,
    trigger: str = "task_run",
) -> tuple[bool, str]:
    """若追剧任务开启了「订阅完成后自动删除」且已满足完结+集齐条件，则写操作日志并安全删除任务本身（不删网盘文件/STRM）。"""
    from app.models.task import Task
    from app.services import operation_logs
    from app.services.tasks import delete_task

    task = db.get(Task, int(task_id))
    if task is None:
        return False, "任务不存在"
    if not is_auto_delete_on_complete_enabled(task):
        return False, ""

    completed, reason = evaluate_drama_task_completed(db, task, execution=execution, for_write=True)
    if not completed:
        logger.debug("追剧任务暂不自动删除 task_id=%s reason=%s", task_id, reason)
        return False, reason

    task_name = str(getattr(task, "taskname", "") or f"task#{task_id}")
    task_uid = str(getattr(task, "task_uid", "") or "")
    savepath = str(getattr(task, "savepath", "") or "")
    tmdb_id = getattr(task, "tmdb_id", None)

    summary = f"追剧任务「{task_name}」订阅已完成（{reason}），已按开关自动删除（保留网盘文件与 STRM）"
    operation_logs.write_operation_log(
        db,
        module="drama",
        action="auto_delete_completed",
        status="success",
        trigger=trigger,
        target_type="task",
        target_id=str(task_id),
        target_name=task_name,
        summary=summary,
        detail={
            "task_id": int(task_id),
            "task_uid": task_uid,
            "savepath": savepath,
            "tmdb_id": tmdb_id,
            "reason": reason,
        },
        entries=[("INFO", "auto_delete", summary)],
    )
    delete_task(db, int(task_id))
    try:
        from app.services.notifications.sender import send_runtime_async

        send_runtime_async(
            f"✅ {task_name} 已完结",
            f"追剧任务《{task_name}》已完结并集齐（{reason}），已自动清理任务（保留网盘文件与 STRM）。",
            event_key="sub_completed",
            ctx={
                "task_name": task_name,
                "title_year": task_name,
                "reason": reason,
                "save_path": savepath,
            },
            bind=db.get_bind(),
            job_name=f"完结通知:{task_name[:24]}",
        )
    except Exception as notify_exc:
        logger.debug("追剧完结通知跳过 task_id=%s err=%s", task_id, notify_exc)
    logger.info("已自动删除订阅完成的追剧任务 task_id=%s name=%s reason=%s", task_id, task_name, reason)
    return True, reason
