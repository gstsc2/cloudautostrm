from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from functools import lru_cache
import posixpath
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.guessit_fallback import guessit_episode_numbers
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.services.media_parser import VIDEO_EXTS_WITH_CAS, summarize_directory_episodes
from app.services.tmdb_cache import get_tmdb_detail_cached
import logging
logger = logging.getLogger(__name__)


_VIDEO_EXTS = VIDEO_EXTS_WITH_CAS | frozenset({".zip"})
_MAX_SEASON_DIRS = 20


def _normalize_savepath(savepath: str | None) -> str | None:
    raw = str(savepath or "").strip().replace("\\", "/")
    if not raw:
        return None
    if raw in {"0", "/"}:
        return "/"
    return posixpath.normpath("/" + raw.lstrip("/"))


def matching_snapshot(task, snapshot: TaskSavepathSnapshot | None) -> TaskSavepathSnapshot | None:
    if snapshot and _normalize_savepath(snapshot.savepath) == _normalize_savepath(task.savepath):
        return snapshot
    return None


def _bool_is_dir(payload: dict) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("file_type") is not None:
        value = str(payload.get("file_type"))
        if value in ("0", "dir", "folder"):
            return True
        if value in ("1", "file"):
            return False
    return False


def _pick_name(payload: dict) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or ""
    ).strip()


def _pick_updated_at(payload: dict):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


def _pick_size(payload: dict) -> int | None:
    if payload.get("size") is None:
        return None
    try:
        return int(payload.get("size"))
    except (TypeError, ValueError) as _exc:
        logger.debug("handled exception at services/task_savepath_snapshot.py:113: %s", _exc)
        return None


def _resolve_drive_account_id(db: Session, account_name: str) -> int | None:
    name = str(account_name or "").strip()
    if not name:
        return None
    return db.scalar(select(DriveAccount.id).where(DriveAccount.name == name, DriveAccount.enabled.is_(True)))


def _resolve_dir_fid(adapter: Any, savepath: str) -> str | None:
    if savepath == "/":
        from app.services.lsdir_engine.profiles import get_drive_scan_profile
        return str(get_drive_scan_profile(str(getattr(adapter, "DRIVE_TYPE", "") or "")).root_fid or "0")
    lookup = getattr(adapter, "lookup_savepath_fid", None)
    if callable(lookup):
        return lookup(savepath)
    fid_list = adapter.get_fids([savepath])
    if not isinstance(fid_list, list) or any(not isinstance(row, dict) for row in fid_list):
        raise RuntimeError("网盘返回的保存目录信息不完整")
    if not fid_list:
        return None
    match = None
    for item in fid_list:
        item_path = item.get("file_path") or item.get("path") or item.get("filePath")
        if item_path and _normalize_savepath(str(item_path)) == _normalize_savepath(savepath):
            match = item
            break
    if match is None and len(fid_list) == 1 and not any(fid_list[0].get(k) for k in ("file_path", "path", "filePath")):
        match = fid_list[0]
    fid = match.get("fid") if match else None
    if not fid:
        raise RuntimeError("网盘返回的保存目录信息与请求不符")
    return str(fid)


class SavepathNotCreatedError(RuntimeError):
    """The adapter positively confirmed absence, not an ambiguous batch miss."""


def has_prior_non_empty_snapshot(db: Session, *, task_uid: str, savepath: str | None) -> bool:
    clean_uid = str(task_uid or "").strip()
    normalized = _normalize_savepath(savepath)
    if not clean_uid or not normalized:
        return False
    row = db.execute(
        select(TaskSavepathSnapshot.savepath, TaskSavepathSnapshot.file_count)
        .where(TaskSavepathSnapshot.task_uid == clean_uid)
    ).first()
    if row is None:
        return False
    return _normalize_savepath(row.savepath) == normalized and int(row.file_count or 0) > 0


def fetch_savepath_files(adapter: Any, savepath: str, *, season_folder_template: str = "",
                         require_complete: bool = False) -> list[dict[str, Any]]:
    """Include one bounded level of season folders, keeping flat snapshot entries intact."""
    from app.services.drive_browse import drive_response_ok
    from app.extensions.runtime.drama_orchestrator.common import get_fid
    from app.extensions.runtime.drama_orchestrator.season_subdir import explicit_season, season_dir_number

    fid = _resolve_dir_fid(adapter, savepath)
    if not fid:
        if fid is None and callable(getattr(adapter, "lookup_savepath_fid", None)):
            raise SavepathNotCreatedError("保存目录尚未创建")
        # Legacy batch APIs can also return [] on a partial or failed request.
        raise RuntimeError("无法定位保存目录，请检查路径和账号权限")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    skipped_directory = False

    def collect(folder_fid: str, relative: str = "", number: int | None = None) -> None:
        nonlocal skipped_directory
        location = f"季目录 {relative}" if relative else "保存路径根目录"
        try:
            from app.services.lsdir_engine.completeness import require_complete as verify_listing, scan_listing
            listing = scan_listing(adapter, getattr(adapter, "DRIVE_TYPE", ""), folder_fid)
            if require_complete:
                verify_listing(listing)
        except Exception as exc:
            raise RuntimeError(f"读取{location}失败：{scrub_sensitive_text(str(exc) or type(exc).__name__)}") from exc
        payload = listing if isinstance(listing, dict) else {}
        code = payload.get("code")
        data = payload.get("data")
        items = data.get("list") if isinstance(data, dict) else None
        if not drive_response_ok(payload) or not isinstance(items, list):
            reason = payload.get("message") or payload.get("msg") or f"目录响应不完整（code={code}）"
            raise RuntimeError(f"读取{location}失败：{scrub_sensitive_text(str(reason))}")
        meta = payload.get("metadata") or {}
        if (int(meta.get("_total") or data.get("total") or 0) > len(items)
                or any(x.get(k) for x in (payload, data, meta)
                       for k in ("has_more", "has_next", "truncated", "sampled"))):
            raise RuntimeError(f"读取{location}失败：目录分页不完整")
        for raw in items:
            name = _pick_name(raw) if isinstance(raw, dict) else ""
            if not name:
                raise RuntimeError(f"读取{location}失败：网盘返回了缺少名称的条目")
            if _bool_is_dir(raw):
                season = season_dir_number(name, season_folder_template)
                if relative or season is None:
                    skipped_directory = True
                    continue
                child = get_fid(raw)
                if season is not None and (not str(child or "").strip() or child == str(fid)):
                    raise RuntimeError(f"读取季目录 {name} 失败：目录标识缺失或无效")
                if require_complete and child in seen:
                    raise RuntimeError("季目录标识重复，无法核实完整性")
                if child not in seen:
                    if len(seen) >= _MAX_SEASON_DIRS:
                        if require_complete:
                            raise RuntimeError("季目录超过扫描上限")
                        continue
                    seen.add(child)
                    collect(child, name, season)
                continue
            item = {"file_name": name, "size": _pick_size(raw), "updated_at": _pick_updated_at(raw)}
            if dest_fid := get_fid(raw):
                item["fid"] = str(dest_fid)
            if relative:
                if not _is_video_name(name):
                    continue
                explicit = explicit_season(name)
                item.update(relative_dir=relative, season=number if explicit is None else explicit)
            result.append(item)

    collect(str(fid))
    if require_complete and skipped_directory:
        raise RuntimeError("存在未扫描的子目录，无法确认保存路径完整")
    return result


def _is_video_name(name: str) -> bool:
    base, ext = os.path.splitext(str(name or ""))
    if not base:
        return False
    if not ext:
        return True
    return ext.lower() in _VIDEO_EXTS


def _pick_tv_seasons(details: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    if not isinstance(details, dict):
        return None
    raw = details.get("seasons")
    return raw if isinstance(raw, list) else None


def resolve_saved_latest_progress(
    db: Session,
    *,
    task_uid: str,
    files: list[dict[str, Any]],
    shadow_binding: dict | None = None,
) -> tuple[int | None, int | None, str | None]:
    uid = str(task_uid or "").strip()
    if not uid or not files:
        return None, None, None

    task = db.execute(select(Task).where(Task.task_uid == uid)).scalars().first()
    if task is None:
        return None, None, None
    if str(getattr(task, "task_type", "") or "") != "drama":
        return None, None, None
    if str(getattr(task, "tmdb_media_type", "") or "").strip().lower() != "tv":
        return None, None, None
    try:
        tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    except Exception:
        tmdb_id = 0
    if tmdb_id <= 0:
        return None, None, None

    configured, detail, _update_weekdays, _episode_weekdays, _row = get_tmdb_detail_cached(
        db,
        media_type="tv",
        tmdb_id=tmdb_id,
    )
    if not configured or not isinstance(detail, dict):
        return None, None, None

    from app.services.drama_update_progress import EpisodeSlotMapper

    if shadow_binding is not None:
        shadow_binding.update(work_key=f"tv:{tmdb_id}", detail=detail)
    mapper = EpisodeSlotMapper(detail)
    tv_seasons = _pick_tv_seasons(detail)
    tv_seasons_full = detail.get("seasons_full") if isinstance(detail.get("seasons_full"), list) else None
    savepath_ctx = str(getattr(task, "savepath", "") or "").strip() or str(getattr(task, "taskname", "") or "").strip()
    groups: dict[str, list[str]] = {}
    candidates = []
    for item in files:
        name = str(item.get("file_name") or "").strip() if isinstance(item, dict) else ""
        if name and _is_video_name(name) and is_whole_episode(name):
            candidates.append((item, name))
            groups.setdefault(str(item.get("relative_dir") or ""), []).append(name)
    parents = {rel: f"{savepath_ctx.rstrip('/')}/{rel}" if rel else savepath_ctx for rel in groups}
    summaries = {rel: summarize_directory_episodes(names, parent_dir=parents[rel]) for rel, names in groups.items()}
    best_key: tuple[int, int] | None = None
    best_name: str | None = None
    for item, name in candidates:
        relative = str(item.get("relative_dir") or "")
        season, episode = guessit_episode_numbers(
            name,
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
            parent_dir=parents[relative],
            dir_summary=summaries[relative],
        )
        if relative and item.get("season") is not None:
            season = item["season"]
        season, episode = mapper.from_name(name, season, episode)
        if season is None or episode is None:
            continue
        try:
            key = (int(season), int(episode))
        except Exception as _exc:
            logger.debug("handled exception at services/task_savepath_snapshot.py:222: %s", _exc)
            continue
        if key[0] <= 0 or key[1] <= 0:
            continue
        # Keep the parsed slots alongside the file list. A maximum alone cannot prove coverage.
        item["season"], item["episode"] = key
        if best_key is None or key > best_key:
            best_key = key
            best_name = name
    if best_key is None:
        return None, None, None
    return int(best_key[0]), int(best_key[1]), best_name


def snapshot_segments(snapshot):
    from app.services.drama_variety import segment_evidence

    try:
        files = json.loads(getattr(snapshot, "files_json", None) or "[]")
    except (TypeError, ValueError) as exc:
        logger.debug("忽略无效的分段快照: %s", type(exc).__name__)
        return []
    if not isinstance(files, list):
        return []
    return segment_evidence(
        (item["file_name"], [getattr(snapshot, "savepath", "") or "", item.get("relative_dir") or ""])
        for item in files if isinstance(item, dict) and _is_video_name(item.get("file_name") or "")
    )


def is_whole_episode(name):
    from app.services import drama_variety as variety

    return (is_main_episode_name(name) and variety.role(name) != "derivative"
            and not variety.part_of(name) and not variety.uncertain_part(name))


@lru_cache(maxsize=4096)
def is_main_episode_name(name: str) -> bool:
    from app.services.drama_episode_slot import is_sample_filename
    from app.services.drama_progress_index import extract_content_variant_from_name

    return "预告" not in name and not is_sample_filename(name) and extract_content_variant_from_name(name) == "main"


def snapshot_episode_pairs(snapshot: TaskSavepathSnapshot, *, mapper=None) -> set[tuple[int, int]]:
    """Read distinct video slots, including snapshots captured before slot metadata."""
    from app.services.library_episode_dedup import extract_episode_signature
    from app.services.media_parser import parse_media_path

    try:
        files = json.loads(getattr(snapshot, "files_json", None) or "[]")
    except (TypeError, ValueError):
        return set()
    pairs = set()
    for item in files if isinstance(files, list) else ():
        if not isinstance(item, dict):
            continue
        name = str(item.get("file_name") or "")
        if not _is_video_name(name) or not is_whole_episode(name):
            continue
        if item.get("season") == 0:
            continue
        parsed = parse_media_path(name)
        if parsed.ep_start and parsed.ep_end and 0 < parsed.ep_start < parsed.ep_end <= 2000:
            season = next((s for s in (item.get("season"), parsed.season, snapshot.saved_latest_season)
                           if s is not None), 1)
            if str(season).isdigit() and int(season) > 0:
                pairs.update((int(season), n) for n in range(parsed.ep_start, parsed.ep_end + 1))
            continue
        slot = item if item.get("episode") else extract_episode_signature(name)
        sn, ep = item.get("season", slot.get("season")), slot.get("episode")
        if sn is None:
            sn = snapshot.saved_latest_season if snapshot.saved_latest_season is not None else 1
        if mapper is not None:
            sn, ep = mapper.from_name(name, sn, ep)
        if str(sn).isdigit() and int(sn) > 0 and str(ep).isdigit() and int(ep) > 0:
            pairs.add((int(sn), int(ep)))
    return pairs


def upsert_task_savepath_snapshot(
    db: Session,
    *,
    task_uid: str,
    task_execution_id: int | None,
    drive_account_id: int | None,
    savepath: str,
    files: list[dict[str, Any]],
    saved_latest_season: int | None = None,
    saved_latest_episode: int | None = None,
    saved_latest_name: str | None = None,
) -> TaskSavepathSnapshot:
    files_json = json.dumps(files, ensure_ascii=False)
    file_count = len(files)
    total_size: int | None = 0
    for item in files:
        sz = item.get("size")
        if sz is None:
            total_size = None
            break
        try:
            total_size += int(sz)
        except (TypeError, ValueError):
            total_size = None
            break

    uid = str(task_uid or "").strip()
    if not uid:
        raise ValueError("task_uid required")
    row = db.execute(select(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid == uid)).scalars().first()
    if row is None:
        row = TaskSavepathSnapshot(
            task_uid=uid,
            task_execution_id=task_execution_id,
            drive_account_id=drive_account_id,
            savepath=savepath,
            files_json=files_json,
            file_count=file_count,
            total_size=total_size,
            saved_latest_season=saved_latest_season,
            saved_latest_episode=saved_latest_episode,
            saved_latest_name=saved_latest_name,
            captured_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(row)
        return row

    row.task_execution_id = task_execution_id
    row.drive_account_id = drive_account_id
    row.savepath = savepath
    row.files_json = files_json
    row.file_count = file_count
    row.total_size = total_size
    row.saved_latest_season = saved_latest_season
    row.saved_latest_episode = saved_latest_episode
    row.saved_latest_name = saved_latest_name
    row.captured_at = datetime.now(timezone.utc).replace(tzinfo=None)
    return row


def capture_and_upsert_snapshot(
    db: Session,
    *,
    task_uid: str,
    savepath: str | None,
    adapter: Any,
    account_name: str,
    expected_account_id: int | None = None,
    emit_line: Any | None = None,
) -> TaskSavepathSnapshot | None:
    normalized = _normalize_savepath(savepath)
    if not normalized:
        return None

    # Release the preparation session before calling any drive adapter.
    from contextlib import nullcontext
    from sqlalchemy.pool import SingletonThreadPool, StaticPool
    bind = db.get_bind()
    shared = isinstance(getattr(bind, "pool", None), (StaticPool, SingletonThreadPool))
    with nullcontext(db) if shared else Session(bind) as reader:
        drive_account_id = _resolve_drive_account_id(reader, account_name)
        prepared = reader.execute(select(Task.id, Task.extra_json, Task.account_name, Task.savepath)
                                  .where(Task.task_uid == task_uid)).first()

    try:
        if drive_account_id is None:
            raise RuntimeError("找不到可用的转存账号，请检查账号设置")
        if (prepared and (prepared.account_name and prepared.account_name != account_name
                          or _normalize_savepath(prepared.savepath) != normalized)
                or getattr(adapter, "account_name", None) != account_name
                or getattr(adapter, "account_id", drive_account_id) != drive_account_id
                or expected_account_id is not None and expected_account_id != drive_account_id):
            raise RuntimeError("账号或保存路径不匹配")
        raw_extra = prepared.extra_json if prepared else None
        try:
            extra = json.loads(raw_extra or "{}")
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid task snapshot settings for %s: %s", task_uid, exc)
            extra = {}
        template = extra.get("season_folder_template") if isinstance(extra, dict) and extra.get("auto_season_subdir") is True else ""
        from app.services.drama_slot_cutover_fence import Control, now, reconcile_expired

        started = now()
        files = fetch_savepath_files(adapter, normalized, season_folder_template=template or "", require_complete=True)
        saved_latest_season = saved_latest_episode = saved_latest_name = None
        shadow_binding = {}
        # TMDB cache misses and shadow recognition must finish before BEGIN IMMEDIATE.
        with nullcontext(db) if shared else Session(bind) as reader:
            try:
                saved_latest_season, saved_latest_episode, saved_latest_name = resolve_saved_latest_progress(
                    reader, task_uid=task_uid, files=files, shadow_binding=shadow_binding)
            except Exception as exc:
                logger.debug("Snapshot progress unavailable (%s)", type(exc).__name__)
                if emit_line:
                    emit_line("快照进度解析失败")
            if prepared:
                # Include otherwise unrecognized period names in the shadow sample.
                name = saved_latest_name or next((f["file_name"] for f in files[:32]
                                                  if _is_video_name(f.get("file_name", ""))), None)
                if name:
                    _offer_shadow(reader, prepared.id, task_uid, name, saved_latest_season,
                                  saved_latest_episode, **shadow_binding)
        if prepared:
            from app.services.drama_writer_scope import guard_callbacks
            guard_callbacks(db, [prepared.id])
        binding = db.execute(select(Task.account_name, Task.savepath).where(Task.task_uid == task_uid)
                             .with_for_update()).first()
        previous = db.execute(select(TaskSavepathSnapshot.drive_account_id, TaskSavepathSnapshot.savepath)
                              .where(TaskSavepathSnapshot.task_uid == task_uid).with_for_update()).first()
        if (getattr(adapter, "account_name", None) != account_name
                or getattr(adapter, "account_id", drive_account_id) != drive_account_id
                or db.scalar(select(DriveAccount.id).where(DriveAccount.name == account_name,
                                                           DriveAccount.enabled.is_(True)).with_for_update()) != drive_account_id
                or (expected_account_id is not None or prepared) and not binding
                or binding and (binding.account_name and binding.account_name != account_name
                                or _normalize_savepath(binding.savepath) != normalized)
                or (not binding or not binding.account_name) and previous and (
                    previous.drive_account_id != drive_account_id
                    or _normalize_savepath(previous.savepath) != normalized
                )):
            raise RuntimeError("账号或保存路径不匹配")
        # A failed mark update must not publish a stale scan, even if the caller
        # catches the refresh error and commits its other work.
        with db.begin_nested():
            snapshot = upsert_task_savepath_snapshot(
                db,
                task_uid=task_uid,
                task_execution_id=None,
                drive_account_id=drive_account_id,
                savepath=normalized,
                files=files,
                saved_latest_season=saved_latest_season,
                saved_latest_episode=saved_latest_episode,
                saved_latest_name=saved_latest_name,
            )
            if prepared and (control := db.get(Control, prepared.id)):
                from app.services.drama_progress_marks import restore_snapshot_replicas
                owner = db.get(Task, prepared.id, populate_existing=True)
                if not owner or owner.task_uid != task_uid:
                    raise RuntimeError("扫描期间任务已被替换")
                restore_snapshot_replicas(db, owner, snapshot, started)
                from app.services.drama_progress_marks import Mark

                mark = db.get(Mark, owner.id)
                if mark and mark.evidence_state == "degraded" and mark.retire_epoch and not files:
                    mark.snapshot_epoch = max(mark.snapshot_epoch, mark.retire_epoch) + 1
                    mark.evidence_state = "retired_empty"
                reconcile_expired(db, control, scan_started_at=started, scanned_destination=(account_name, normalized))
    except SavepathNotCreatedError:
        # The caller alone knows whether this was an explicitly deferred directory.
        raise
    except Exception as e:
        reason = scrub_sensitive_text(str(e) or type(e).__name__)
        message = f"保存路径快照刷新失败，已保留原有进度（{reason}）"
        logger.warning("task_uid=%s %s", task_uid, message)
        if emit_line:
            emit_line(message)
        raise RuntimeError(message) from e

    if emit_line:
        emit_line(f"保存路径快照: OK（{len(files)} 个文件）")
        if saved_latest_season is not None and saved_latest_episode is not None:
            emit_line(f"快照进度解析: S{int(saved_latest_season):02d}E{int(saved_latest_episode):02d}")
        else:
            emit_line("快照进度解析: 未识别到剧集文件")
    return snapshot


_shadow = None


def _offer_shadow(db, tid, uid, name, season, episode, *, work_key="", detail=None):
    """Process a bounded local sample before the snapshot writer takes any locks."""
    global _shadow
    try:
        from app.services.drama_migration_flags import get_drama_migration_flags

        flags = get_drama_migration_flags(db)
        if _shadow is not None:
            _shadow.update_flags(flags)
        if not flags.recognition_shadow_enabled or flags.drama_high_risk_freeze:
            return
        from app.services.recognition.contracts import RecognitionContext, RecognitionRequest
        from app.services.recognition.shadow import ShadowDispatcher

        if _shadow is None:
            _shadow = ShadowDispatcher(os.urandom(32), flags)
        from app.services.variety_engine.calendar import Calendar

        work = work_key or f"task:{uid}"
        calendar = Calendar.from_details(work, detail) if detail else None
        context = RecognitionContext(task_id=tid, task_uid=uid, work_key=work, tmdb_snapshot=calendar)
        _shadow.submit("savepath_snapshot", RecognitionRequest(name, source_kind="snapshot"),
                       context, dict(season=season, episode=episode))
        _shadow.drain(limit=4)
    except Exception as exc:
        logger.debug("Snapshot shadow sample skipped (%s)", type(exc).__name__)
