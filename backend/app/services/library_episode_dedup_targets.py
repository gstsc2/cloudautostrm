"""WP-3A: 追剧判重目标库解析与多源扫描辅助模块（从 library_episode_dedup.py 拆薄）。

核心能力：
1. 自动将追剧任务经 `SyncTaskDramaLink` 关联的跨盘同步目标账号与本地同步目标目录并入去重扫描集合，
   彻底解决开启 `delete_source_after_sync=True` 删源后下一轮全集重复转存；
2. 拆分 `lsdir_cache` / `MonitorFileRecord` / 本地目标目录的去重扫描与详细画质元数据收集。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import posixpath
from typing import Any, Callable, Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource
from app.models.sync_file_snapshot import SyncFileSnapshot
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.services.openlist_mount_mappings import discover_sources, snapshot_in_scope, valid_source_task

logger = logging.getLogger(__name__)

_LOCAL_WALK_MAX_DEPTH = 8
_LOCAL_WALK_MAX_FILES = 20000


@dataclass
class DedupScanTargets:
    acc_ids: list[int] = field(default_factory=list)
    target_acc_names: set[str] = field(default_factory=set)
    acc_name_to_id: dict[str, int] = field(default_factory=dict)
    acc_info_by_id: dict[int, tuple[str, str]] = field(default_factory=dict)
    local_target_dirs: list[str] = field(default_factory=list)
    linked_target_account_ids: set[int] = field(default_factory=set)
    linked_sync_tasks: list[SyncTask] = field(default_factory=list)
    snapshot_prefixes: dict[int, str] = field(default_factory=dict)
    has_delete_source_sync: bool = False


def _sync_strategy(strategy_json: str | None) -> dict[str, Any]:
    if not strategy_json:
        return {}
    try:
        obj = json.loads(strategy_json)
    except (TypeError, ValueError) as exc:
        logger.debug("parse sync_task.strategy_json skipped: %s", exc)
        return {}
    return obj if isinstance(obj, dict) else {}


def _sync_task_deletes_source(strategy_json: str | None) -> bool:
    return _sync_strategy(strategy_json).get("delete_source_after_sync") is True


def _normalize_cloud_rel_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    stripped = text.strip("/")
    return "/" if not stripped else "/" + stripped


def _strategy_fake_ext(raw: str | None) -> str:
    ext = str(_sync_strategy(raw).get("fake_ext") or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = "." + ext
    return "" if len(ext) > 12 or any(c in ext for c in ("/", "\\", "..")) else ext


def load_sync_fake_exts(db: Session, account_ids: list[int]) -> dict[int, list[tuple[str, str]]]:
    """按目标账号和目录边界限定假后缀，避免把其他目录的图片当作视频。"""
    rules: dict[int, list[tuple[str, str]]] = {}
    rows = db.execute(select(SyncTask.target_account_id, SyncTask.target_path, SyncTask.strategy_json).where(
        SyncTask.target_account_id.in_(account_ids), SyncTask.enabled.is_(True),
    ))
    for aid, root, strategy in rows:
        if ext := _strategy_fake_ext(strategy):
            prefix = _normalize_cloud_rel_path(root).rstrip("/") + "/"
            rules.setdefault(int(aid), []).append((prefix, ext))
    return rules


def strip_sync_fake_ext(path: str, rules: Iterable[tuple[str, str]], video_exts: set[str] | frozenset[str]) -> str:
    for prefix, ext in rules:
        if ext and path.startswith(prefix) and path.lower().endswith(ext):
            original = path[:-len(ext)]
            if posixpath.splitext(original)[1].lower() in video_exts:
                return original
    return path


def _paths_overlap_segment(norm_savepath: str, norm_src: str) -> bool:
    """严格按 `/` 段边界判断两个云盘路径是否包含/重叠（兼容根目录 `"/"` 且绝不拼出 `"//"`）。"""
    if not norm_savepath or not norm_src:
        return False
    if norm_src == "/":
        return norm_savepath.startswith("/")
    if norm_savepath == "/":
        return False
    return (
        norm_savepath == norm_src
        or norm_savepath.startswith(norm_src + "/")
        or norm_src.startswith(norm_savepath + "/")
    )


def _find_linked_sync_tasks(
    db: Session,
    *,
    task_uid: str | None,
    taskname: str,
    requested_acc_ids: list[int],
    savepath: str | None = None,
    snapshot_prefixes: dict[int, str] | None = None,
) -> list[SyncTask]:
    uids: list[str] = []
    clean_uid = str(task_uid or "").strip()
    if clean_uid:
        uids.append(clean_uid)
    elif taskname and str(taskname).strip():
        found_uids = (
            db.execute(
                select(Task.task_uid).where(
                    Task.taskname == str(taskname).strip(),
                    Task.task_uid.is_not(None),
                )
            )
            .scalars()
            .all()
        )
        uids.extend(str(u).strip() for u in found_uids if str(u or "").strip())

    linked_tasks: dict[int, SyncTask] = {}
    if uids:
        rows = (
            db.execute(
                select(SyncTask, SyncTaskDramaLink.task_uid, SyncTaskDramaLink.sync_task_uid)
                .join(SyncTaskDramaLink, SyncTaskDramaLink.sync_task_uid == SyncTask.uid)
                .where(SyncTaskDramaLink.task_uid.in_(uids), SyncTask.enabled.is_(True))
            )
            .all()
        )
        for st, linked_uid, sync_uid in rows:
            if st.source_type == "openlist" and (uids != [linked_uid] or sync_uid != st.uid or not valid_source_task(st)):
                continue
            linked_tasks[int(st.id)] = st

    if not linked_tasks and requested_acc_ids:
        rows = (
            db.execute(
                select(SyncTask)
                .join(SyncTaskDramaLink, SyncTaskDramaLink.sync_task_uid == SyncTask.uid)
                .where(
                    SyncTask.source_account_id.in_(requested_acc_ids),
                    SyncTask.source_type != "openlist",
                    SyncTask.enabled.is_(True),
                )
            )
            .scalars()
            .all()
        )
        for st in rows:
            linked_tasks[int(st.id)] = st

    # v3.3.0 WP-5 Stage 3: 无条件按源账号 + 段边界路径自动发现独立「同步后删除源文件」同步任务（不被 Stage 1/2 遮蔽）
    raw_savepath = savepath
    eff_savepath = _normalize_cloud_rel_path(savepath)
    if not eff_savepath:
        lookup_sp: str | None = None
        if uids:
            lookup_sp = db.execute(select(Task.savepath).where(Task.task_uid.in_(uids)).limit(1)).scalar_one_or_none()
        elif taskname and str(taskname).strip():
            lookup_sp = db.execute(
                select(Task.savepath).where(Task.taskname == str(taskname).strip()).limit(1)
            ).scalar_one_or_none()
        raw_savepath = lookup_sp if len(uids) == 1 else None
        eff_savepath = _normalize_cloud_rel_path(lookup_sp)

    if requested_acc_ids and eff_savepath:
        standalone_rows = (
            db.execute(
                select(SyncTask).where(
                    SyncTask.enabled.is_(True),
                    SyncTask.source_account_id.in_(requested_acc_ids),
                )
            )
            .scalars()
            .all()
        )
        for st in standalone_rows:
            src_type = str(getattr(st, "source_type", "") or "").strip().lower()
            if src_type in ("local", "openlist"):
                continue
            if not _sync_task_deletes_source(st.strategy_json):
                continue
            norm_src = _normalize_cloud_rel_path(getattr(st, "source_path", None))
            if _paths_overlap_segment(eff_savepath, norm_src):
                linked_tasks[int(st.id)] = st

        try:
            for st, prefix in discover_sources(db, requested_acc_ids, raw_savepath):
                if _sync_task_deletes_source(st.strategy_json) and int(st.id) not in linked_tasks:
                    linked_tasks[int(st.id)] = st
                    if prefix and snapshot_prefixes is not None:
                        snapshot_prefixes[int(st.id)] = prefix
        except (ValueError, RuntimeError) as exc:
            logger.warning("OpenList 挂载配置无法确认，仅保留显式关联的任务（%s）", type(exc).__name__)

    return list(linked_tasks.values())


def _resolve_local_sync_dirs(raw_target_path: str) -> list[str]:
    """M-4: 同时解析 data/sync/<rel>（对齐 sync_executor._local_sync_root()）与已存在的绝对路径，防根目录错位。"""
    text = str(raw_target_path or "").strip()
    if not text:
        return []
    out: list[str] = []
    # 1) 对齐 sync_executor._local_sync_root() 下的 data/sync/<rel>
    try:
        from app.services.sync_tasks import _local_sync_root

        root = _local_sync_root().resolve()
        rel_clean = text.replace("\\", "/").lstrip("/")
        if rel_clean and ".." not in Path(rel_clean).parts:
            under_root = (root / rel_clean).resolve()
            if under_root.is_relative_to(root) and under_root.exists() and under_root.is_dir():
                out.append(str(under_root))
        elif not rel_clean and root.exists() and root.is_dir():
            out.append(str(root))
    except Exception as exc:
        logger.debug("resolve _local_sync_root target skipped path=%s err=%s", text, exc)
    # 2) 兼容显式存在的绝对路径（如宿主机挂载目录或隔离测试 tmp_path）
    try:
        p = Path(text)
        if p.is_absolute() and p.exists() and p.is_dir():
            ps = str(p.resolve())
            if ps not in out:
                out.append(ps)
    except OSError as exc:
        logger.debug("resolve absolute local sync dir skipped path=%s err=%s", text, exc)
    return out


def resolve_dedup_scan_targets(
    db: Session,
    *,
    account_name: str | None = None,
    account_names: Iterable[str] | None = None,
    task_uid: str | None = None,
    taskname: str = "",
    savepath: str | None = None,
) -> DedupScanTargets:
    """解析判重扫描目标：合并源账号、首选账号及 SyncTaskDramaLink 关联目标云盘账号与本地目标目录。"""
    targets = DedupScanTargets()
    all_acc_rows = db.execute(
        select(DriveAccount.id, DriveAccount.name, DriveAccount.drive_type, DriveAccount.enabled)
    ).all()
    id_to_name: dict[int, str] = {}
    for aid_row, aname_row, adrive_row, _aen in all_acc_rows:
        aid_int = int(aid_row)
        aname_s = str(aname_row or "").strip()
        adrive_s = str(adrive_row or "").strip().lower()
        targets.acc_info_by_id[aid_int] = (aname_s, adrive_s)
        if aname_s:
            targets.acc_name_to_id[aname_s] = aid_int
            id_to_name[aid_int] = aname_s

    requested_names: list[str] = []
    for nm in list(account_names or ()) + ([account_name] if account_name else []):
        s = str(nm or "").strip()
        if s and s not in requested_names:
            requested_names.append(s)
    targets.target_acc_names.update(requested_names)
    for nm in requested_names:
        aid = targets.acc_name_to_id.get(nm)
        if aid is not None and aid not in targets.acc_ids:
            targets.acc_ids.append(aid)

    # WP-3A: 自动并入关联 SyncTaskDramaLink 的目标云盘账号与本地路径（防 delete_source_after_sync=True 删源重存）
    try:
        linked_syncs = _find_linked_sync_tasks(
            db,
            task_uid=task_uid,
            taskname=taskname,
            requested_acc_ids=list(targets.acc_ids),
            savepath=savepath,
            snapshot_prefixes=targets.snapshot_prefixes,
        )
        for st in linked_syncs:
            targets.linked_sync_tasks.append(st)
            if _sync_task_deletes_source(st.strategy_json):
                targets.has_delete_source_sync = True
            t_type = str(st.target_type or "").strip().lower()
            if t_type == "local":
                local_root = str(st.target_path or "")
                if prefix := targets.snapshot_prefixes.get(int(st.id)):
                    local_root = posixpath.join(local_root, prefix)
                for resolved_dir in _resolve_local_sync_dirs(local_root):
                    if resolved_dir not in targets.local_target_dirs:
                        targets.local_target_dirs.append(resolved_dir)
            elif st.target_account_id is not None:
                t_aid = int(st.target_account_id)
                targets.linked_target_account_ids.add(t_aid)
                if t_aid not in targets.acc_ids:
                    targets.acc_ids.append(t_aid)
                t_name = id_to_name.get(t_aid)
                if t_name:
                    targets.target_acc_names.add(t_name)
    except Exception as exc:
        logger.debug("resolve SyncTaskDramaLink dedup targets skipped: %s", exc)

    if not targets.acc_ids:
        targets.acc_ids = [int(aid_row) for aid_row, _an, _ad, aen in all_acc_rows if aen]
    return targets


def _iter_local_video_files(local_dirs: Iterable[str], video_exts: set[str] | frozenset[str]) -> Iterable[tuple[Path, int]]:
    visited_files = 0
    for raw_dir in local_dirs:
        p = Path(str(raw_dir or "").strip())
        if not raw_dir or not p.exists() or not p.is_dir():
            continue
        root_resolved = p.resolve()
        root_depth = len(root_resolved.parts)
        for cur_root, dirs, files in os.walk(root_resolved, followlinks=False):
            cur_path = Path(cur_root)
            if len(cur_path.parts) - root_depth >= _LOCAL_WALK_MAX_DEPTH:
                dirs[:] = []
            dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in ("@eadir", "#recycle", "$recycle.bin")]
            for fn in files:
                visited_files += 1
                if visited_files > _LOCAL_WALK_MAX_FILES:
                    return
                ext = os.path.splitext(fn)[1].lower()
                if ext not in video_exts or ext == ".strm":
                    continue
                fpath = cur_path / fn
                if fpath.is_symlink():
                    continue
                try:
                    fsize = int(fpath.stat().st_size)
                except OSError as exc:
                    logger.debug("stat local target video skipped path=%s: %s", fpath, exc)
                    fsize = 0
                yield fpath, fsize


def scan_local_target_dirs_episodes(
    local_dirs: Iterable[str],
    *,
    work_tokens: list[str],
    is_movie_hint: bool,
    existing_keys: set[tuple[str, ...]],
    video_exts: set[str] | frozenset[str],
    movie_size_min_bytes: int,
    path_matches_work: Callable[[str, list[str]], bool],
    extract_sig: Callable[..., dict[str, Any]],
) -> None:
    for fpath, fsize in _iter_local_video_files(local_dirs, video_exts):
        fp = fpath.as_posix()
        fn = fpath.name
        work_matched = path_matches_work(fp, work_tokens)
        sig = extract_sig(fn, full_path=fp)
        if work_matched:
            existing_keys.update(sig["keys"])
            if sig["episode"] is None and sig["period"] is None:
                yr = sig.get("movie_year")
                if yr:
                    for wt in work_tokens:
                        existing_keys.add(("movie_ty", wt, str(yr)))
                if fsize >= movie_size_min_bytes:
                    lib_title = (sig.get("movie_titles") or ("",))[0]
                    existing_keys.add(("movie_size", str(fsize), lib_title))
        elif is_movie_hint and sig["episode"] is None and sig["period"] is None:
            for k in sig["keys"]:
                if k[0] == "movie_ty":
                    existing_keys.add(k)
            if fsize >= movie_size_min_bytes:
                lib_title = (sig.get("movie_titles") or ("",))[0]
                existing_keys.add(("movie_size", str(fsize), lib_title))


def scan_local_target_dirs_detailed(
    local_dirs: Iterable[str],
    *,
    work_tokens: list[str],
    is_movie_hint: bool,
    eff_media_type: str,
    taskname: str,
    video_exts: set[str] | frozenset[str],
    path_matches_work: Callable[[str, list[str]], bool],
    extract_sig: Callable[..., dict[str, Any]],
    add_meta: Callable[[Any], None],
    meta_cls: type[Any],
) -> None:
    from app.services.drama_quality_policy import derive_episode_key, parse_media_quality

    for fpath, fsize in _iter_local_video_files(local_dirs, video_exts):
        fp = fpath.as_posix()
        fn = fpath.name
        work_matched = path_matches_work(fp, work_tokens)
        if not work_matched and is_movie_hint:
            sig = extract_sig(fn, full_path=fp)
            if sig["episode"] is None and sig["period"] is None:
                for mt in sig.get("movie_titles") or ():
                    if any(wt == mt or wt in mt or mt in wt for wt in work_tokens):
                        work_matched = True
                        break
        if not work_matched:
            continue
        ep_key = derive_episode_key(fn, media_type=eff_media_type, taskname=taskname)
        size_int = fsize if fsize > 0 else None
        q_info = parse_media_quality(fn, file_size=size_int)
        try:
            ingested = datetime.fromtimestamp(fpath.stat().st_mtime, tz=timezone.utc)
        except OSError as exc:
            logger.debug("stat mtime local target skipped path=%s: %s", fpath, exc)
            ingested = None
        add_meta(
            meta_cls(
                ep_key=ep_key,
                file_name=fn,
                size=size_int,
                resolution_rank=q_info.rank,
                hdr_tag=q_info.hdr_tag,
                full_path=fp,
                fid=fp,
                account_id=None,
                account_name="local",
                drive_type="local",
                ingested_at=ingested,
                quality_label=q_info.label,
            )
        )


def scan_sync_snapshots_for_episodes(
    db: Session,
    *,
    targets: DedupScanTargets,
    work_tokens: list[str],
    is_movie_hint: bool,
    existing_keys: set[tuple[str, ...]],
    video_exts: set[str] | frozenset[str],
    movie_size_min_bytes: int,
    path_matches_work: Callable[[str, list[str]], bool],
    extract_sig: Callable[..., dict[str, Any]],
) -> None:
    """M-4: 将关联 SyncTask 的 SyncFileSnapshot(side='target', is_dir=False) 纳入判重（覆盖未重扫 lsdir 与 openlist 目标）。"""
    if not targets.linked_sync_tasks:
        return
    sync_by_id = {int(st.id): st for st in targets.linked_sync_tasks if getattr(st, "id", None) is not None}
    if not sync_by_id:
        return
    rows = db.execute(
        select(SyncFileSnapshot.sync_task_id, SyncFileSnapshot.rel_path, SyncFileSnapshot.size).where(
            SyncFileSnapshot.sync_task_id.in_(list(sync_by_id.keys())),
            SyncFileSnapshot.side == "target",
            SyncFileSnapshot.is_dir.is_(False),
        )
    ).all()
    suffixes = {key: [("", _strategy_fake_ext(task.strategy_json))] for key, task in sync_by_id.items()}
    for st_id, rel_path, size in rows:
        st = sync_by_id.get(int(st_id))
        if st is None or not snapshot_in_scope(st, rel_path, targets.snapshot_prefixes.get(int(st_id))):
            continue
        rel = str(rel_path or "").replace("\\", "/").lstrip("/")
        if not rel:
            continue
        base = "/" + str(st.target_path or "").replace("\\", "/").strip("/")
        fp = posixpath.join(base, rel) if base != "/" else "/" + rel
        fn = strip_sync_fake_ext(posixpath.basename(fp), suffixes[int(st_id)], video_exts)
        if os.path.splitext(fn)[1].lower() not in video_exts:
            continue
        work_matched = path_matches_work(fp, work_tokens)
        sig = extract_sig(fn, full_path=fp)
        if work_matched:
            existing_keys.update(sig["keys"])
            if sig["episode"] is None and sig["period"] is None:
                yr = sig.get("movie_year")
                if yr:
                    for wt in work_tokens:
                        existing_keys.add(("movie_ty", wt, str(yr)))
                if size is not None and int(size) >= movie_size_min_bytes:
                    lib_title = (sig.get("movie_titles") or ("",))[0]
                    existing_keys.add(("movie_size", str(int(size)), lib_title))
        elif is_movie_hint and sig["episode"] is None and sig["period"] is None:
            for k in sig["keys"]:
                if k[0] == "movie_ty":
                    existing_keys.add(k)
            if size is not None and int(size) >= movie_size_min_bytes:
                lib_title = (sig.get("movie_titles") or ("",))[0]
                existing_keys.add(("movie_size", str(int(size)), lib_title))


def scan_sync_snapshots_for_detailed(
    db: Session,
    *,
    targets: DedupScanTargets,
    work_tokens: list[str],
    is_movie_hint: bool,
    eff_media_type: str,
    taskname: str,
    video_exts: set[str] | frozenset[str],
    path_matches_work: Callable[[str, list[str]], bool],
    extract_sig: Callable[..., dict[str, Any]],
    add_meta: Callable[[Any], None],
    meta_cls: type[Any],
) -> None:
    """M-4: 将关联 SyncTask 的 SyncFileSnapshot(side='target', is_dir=False) 纳入洗版详细元数据。"""
    from app.services.drama_quality_policy import derive_episode_key, parse_media_quality

    if not targets.linked_sync_tasks:
        return
    sync_by_id = {int(st.id): st for st in targets.linked_sync_tasks if getattr(st, "id", None) is not None}
    if not sync_by_id:
        return
    rows = db.execute(
        select(SyncFileSnapshot.sync_task_id, SyncFileSnapshot.rel_path, SyncFileSnapshot.size, SyncFileSnapshot.modified_at).where(
            SyncFileSnapshot.sync_task_id.in_(list(sync_by_id.keys())),
            SyncFileSnapshot.side == "target",
            SyncFileSnapshot.is_dir.is_(False),
        )
    ).all()
    suffixes = {key: [("", _strategy_fake_ext(task.strategy_json))] for key, task in sync_by_id.items()}
    for st_id, rel_path, size, modified_at in rows:
        st = sync_by_id.get(int(st_id))
        if st is None or not snapshot_in_scope(st, rel_path, targets.snapshot_prefixes.get(int(st_id))):
            continue
        rel = str(rel_path or "").replace("\\", "/").lstrip("/")
        if not rel:
            continue
        base = "/" + str(st.target_path or "").replace("\\", "/").strip("/")
        fp = posixpath.join(base, rel) if base != "/" else "/" + rel
        fn = strip_sync_fake_ext(posixpath.basename(fp), suffixes[int(st_id)], video_exts)
        if os.path.splitext(fn)[1].lower() not in video_exts:
            continue
        work_matched = path_matches_work(fp, work_tokens)
        if not work_matched and is_movie_hint:
            sig = extract_sig(fn, full_path=fp)
            if sig["episode"] is None and sig["period"] is None:
                work_matched = any(
                    any(wt == mt or wt in mt or mt in wt for wt in work_tokens)
                    for mt in (sig.get("movie_titles") or ())
                )
        if not work_matched:
            continue
        t_aid = int(st.target_account_id) if st.target_account_id is not None else None
        acc_nm, drv_tp = targets.acc_info_by_id.get(t_aid, ("", str(st.target_type or ""))) if t_aid is not None else (str(st.target_type or "sync"), str(st.target_type or ""))
        size_int = int(size) if size is not None and int(size) > 0 else None
        q_info = parse_media_quality(fn, file_size=size_int)
        ingested = datetime.fromtimestamp(float(modified_at), tz=timezone.utc) if modified_at and float(modified_at) > 0 else None
        add_meta(
            meta_cls(
                ep_key=derive_episode_key(fn, media_type=eff_media_type, taskname=taskname),
                file_name=fn, size=size_int, resolution_rank=q_info.rank, hdr_tag=q_info.hdr_tag,
                full_path=fp, fid=fp, account_id=t_aid, account_name=acc_nm, drive_type=drv_tp,
                ingested_at=ingested, quality_label=q_info.label,
            )
        )


def collect_lsdir_scan_stats(
    db: Session,
    acc_ids: list[int],
    ensure_utc_dt: Callable[[datetime | None], datetime | None],
) -> tuple[set[int], dict[int, set[str]], dict[int, datetime]]:
    accounts_with_cache: set[int] = set()
    cached_paths_by_acc: dict[int, set[str]] = {}
    latest_cache_scan_by_acc: dict[int, datetime] = {}
    if not acc_ids:
        return accounts_with_cache, cached_paths_by_acc, latest_cache_scan_by_acc
    scan_stats = db.execute(
        select(DriveAccountLsdirCache.account_id, func.max(DriveAccountLsdirCache.scanned_at))
        .where(DriveAccountLsdirCache.account_id.in_(acc_ids))
        .group_by(DriveAccountLsdirCache.account_id)
    ).all()
    for stat_aid, stat_max_dt in scan_stats:
        aid_int = int(stat_aid)
        accounts_with_cache.add(aid_int)
        cached_paths_by_acc.setdefault(aid_int, set())
        if stat_max_dt is not None:
            dt_utc = ensure_utc_dt(stat_max_dt)
            if dt_utc is not None:
                latest_cache_scan_by_acc[aid_int] = dt_utc
    return accounts_with_cache, cached_paths_by_acc, latest_cache_scan_by_acc


def scan_lsdir_cache_for_episodes(
    db: Session,
    *,
    acc_ids: list[int],
    custom_redundant_by_acc: dict[int, Any],
    cached_paths_by_acc: dict[int, set[str]],
    work_tokens: list[str],
    is_movie_hint: bool,
    existing_keys: set[tuple[str, ...]],
    video_exts: set[str] | frozenset[str],
    movie_size_min_bytes: int,
    is_excluded_path: Callable[..., bool],
    path_matches_work: Callable[[str, list[str]], bool],
    extract_sig: Callable[..., dict[str, Any]],
) -> None:
    from app.services.dl302_strm import is_staging_path

    if not acc_ids:
        return
    suffixes = load_sync_fake_exts(db, acc_ids)
    last_cache_id = 0
    while True:
        batch_rows = (
            db.execute(
                select(
                    DriveAccountLsdirCache.id,
                    DriveAccountLsdirCache.account_id,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.name,
                    DriveAccountLsdirCache.size,
                )
                .where(
                    DriveAccountLsdirCache.account_id.in_(acc_ids),
                    DriveAccountLsdirCache.is_dir.is_(False),
                    DriveAccountLsdirCache.id > last_cache_id,
                )
                .order_by(DriveAccountLsdirCache.id.asc())
                .limit(5000)
            )
            .all()
        )
        if not batch_rows:
            break
        last_cache_id = int(batch_rows[-1][0])
        for _rid, row_aid, full_path, name, size in batch_rows:
            fp = str(full_path or "")
            norm_fp = "/" + fp.replace("\\", "/").strip("/")
            cached_paths_by_acc.setdefault(int(row_aid), set()).add(norm_fp.lower())
            if is_staging_path(fp) or is_excluded_path(norm_fp, custom_redundant_root=custom_redundant_by_acc.get(int(row_aid))):
                continue
            fn = str(name or posixpath.basename(fp))
            if rules := suffixes.get(int(row_aid)):
                fn = posixpath.basename(strip_sync_fake_ext(norm_fp, rules, video_exts))
            if os.path.splitext(fn)[1].lower() not in video_exts:
                continue
            work_matched = path_matches_work(fp, work_tokens)
            sig = extract_sig(fn, full_path=fp)
            if work_matched:
                existing_keys.update(sig["keys"])
                if sig["episode"] is None and sig["period"] is None:
                    yr = sig.get("movie_year")
                    if yr:
                        for wt in work_tokens:
                            existing_keys.add(("movie_ty", wt, str(yr)))
                    if size is not None and int(size) >= movie_size_min_bytes:
                        lib_title = (sig.get("movie_titles") or ("",))[0]
                        existing_keys.add(("movie_size", str(int(size)), lib_title))
            elif is_movie_hint and sig["episode"] is None and sig["period"] is None:
                for k in sig["keys"]:
                    if k[0] == "movie_ty":
                        existing_keys.add(k)
                if size is not None and int(size) >= movie_size_min_bytes:
                    lib_title = (sig.get("movie_titles") or ("",))[0]
                    existing_keys.add(("movie_size", str(int(size)), lib_title))


def scan_monitor_records_for_episodes(
    db: Session,
    *,
    targets: DedupScanTargets,
    account_name: str | None,
    custom_redundant_by_acc: dict[int, Any],
    accounts_with_cache: set[int],
    cached_paths_by_acc: dict[int, set[str]],
    latest_cache_scan_by_acc: dict[int, datetime],
    work_tokens: list[str],
    tmdb_id: int | None,
    is_movie_hint: bool,
    existing_keys: set[tuple[str, ...]],
    movie_size_min_bytes: int,
    is_excluded_path: Callable[..., bool],
    path_matches_work: Callable[[str, list[str]], bool],
    norm_title: Callable[[str | None], str],
    extract_sig: Callable[..., dict[str, Any]],
    extract_ver_part: Callable[[str], tuple[str, str]],
) -> None:
    now_utc = datetime.now(timezone.utc)
    grace_cutoff = now_utc - timedelta(minutes=5)
    target_acc_name = str(account_name or "").strip()

    mrows = db.execute(
        select(
            MonitorFileRecord.dest_path,
            MonitorFileRecord.identified_json,
            MonitorFileRecord.plan_json,
            MonitorFileRecord.name,
            MonitorFileRecord.size,
            MonitorFileRecord.processed_at,
            MonitorFileRecord.updated_at,
            MonitorSource.source_type,
            MonitorSource.account_name,
        )
        .outerjoin(MonitorSource, MonitorFileRecord.source_id == MonitorSource.id)
        .where(MonitorFileRecord.status.in_(("applied", "organized", "done")))
        .order_by(MonitorFileRecord.id.desc())
        .limit(2000)
    ).all()
    for dest_path, identified_json, plan_json_raw, rec_name, rec_size, rec_proc_at, rec_upd_at, src_type, src_acc_name in mrows:
        tp = str(dest_path or "")
        src_type_s = str(src_type or "account").strip().lower()
        plan_target_acc = ""
        if plan_json_raw:
            try:
                pj_obj = json.loads(plan_json_raw)
                if isinstance(pj_obj, dict):
                    plan_target_acc = str(pj_obj.get("target_account_name") or pj_obj.get("target_account") or "").strip()
            except (ValueError, TypeError) as exc:
                logger.debug("parse plan_json skipped: %s", exc)
        src_acc_s = plan_target_acc or str(src_acc_name or "").strip()
        if targets.target_acc_names and src_type_s != "local" and src_acc_s and src_acc_s not in targets.target_acc_names:
            continue
        if src_type_s == "local":
            if tp and not Path(tp).is_file():
                continue
        else:
            rec_aid = targets.acc_name_to_id.get(src_acc_s)
            if rec_aid is None and target_acc_name:
                rec_aid = targets.acc_name_to_id.get(target_acc_name)
            if tp and is_excluded_path(tp, custom_redundant_root=custom_redundant_by_acc.get(rec_aid) if rec_aid is not None else None):
                continue
            if rec_aid is not None and rec_aid in accounts_with_cache:
                norm_tp = ("/" + tp.replace("\\", "/").strip("/")).lower() if tp else ""
                if not norm_tp or norm_tp not in cached_paths_by_acc.get(rec_aid, set()):
                    rec_ts = rec_proc_at or rec_upd_at
                    if rec_ts is not None and rec_ts.tzinfo is None:
                        rec_ts = rec_ts.replace(tzinfo=timezone.utc)
                    last_scan = latest_cache_scan_by_acc.get(rec_aid)
                    if not (rec_ts is not None and rec_ts >= grace_cutoff and (last_scan is None or rec_ts > last_scan)):
                        continue
        ident: dict[str, Any] = {}
        if identified_json:
            try:
                parsed_ident = json.loads(identified_json)
                if isinstance(parsed_ident, dict):
                    ident = parsed_ident
            except Exception as exc:
                logger.debug("解析 MonitorFileRecord.identified_json 失败: %s", exc)
        rec_tmdb_id = ident.get("tmdb_id")
        rec_title = str(ident.get("title") or "")
        rec_media_type = str(ident.get("media_type") or "").strip().lower()
        rec_year = str(ident.get("year") or "").strip() or None
        sn, ep = ident.get("season"), ident.get("episode")
        tmdb_matched = bool(tmdb_id and int(tmdb_id) > 0 and rec_tmdb_id and int(rec_tmdb_id) == int(tmdb_id))
        if not (tmdb_matched or path_matches_work(tp, work_tokens) or path_matches_work(rec_title, work_tokens)):
            continue
        if rec_media_type == "movie" or (ep is None and is_movie_hint):
            if rec_tmdb_id and int(rec_tmdb_id) > 0:
                existing_keys.add(("movie_tmdb", str(int(rec_tmdb_id))))
            norm_rt = norm_title(rec_title)
            if norm_rt and rec_year:
                existing_keys.add(("movie_ty", norm_rt, rec_year))
            if tp:
                existing_keys.update(extract_sig(posixpath.basename(tp), full_path=tp)["keys"])
            if rec_size and int(rec_size) >= movie_size_min_bytes:
                existing_keys.add(("movie_size", str(int(rec_size)), norm_rt))
        else:
            if tp:
                existing_keys.update(extract_sig(posixpath.basename(tp), full_path=tp)["keys"])
            if ep is not None:
                v_tag, p_tag = extract_ver_part(posixpath.basename(tp or rec_name or ""))
                existing_keys.add(("se", str(1 if sn is None else int(sn)), str(int(ep)), p_tag, v_tag))


def scan_lsdir_cache_for_detailed(
    db: Session,
    *,
    targets: DedupScanTargets,
    custom_redundant_by_acc: dict[int, Any],
    cached_paths_by_acc: dict[int, set[str]],
    work_tokens: list[str],
    is_movie_hint: bool,
    eff_media_type: str,
    taskname: str,
    video_exts: set[str] | frozenset[str],
    is_excluded_path: Callable[..., bool],
    path_matches_work: Callable[[str, list[str]], bool],
    extract_sig: Callable[..., dict[str, Any]],
    ensure_utc_dt: Callable[[datetime | None], datetime | None],
    add_meta: Callable[[Any], None],
    meta_cls: type[Any],
) -> None:
    from app.services.dl302_strm import is_staging_path
    from app.services.drama_quality_policy import derive_episode_key, parse_media_quality

    if not targets.acc_ids:
        return
    suffixes = load_sync_fake_exts(db, targets.acc_ids)
    last_cache_id = 0
    while True:
        batch_rows = (
            db.execute(
                select(
                    DriveAccountLsdirCache.id,
                    DriveAccountLsdirCache.account_id,
                    DriveAccountLsdirCache.drive_type,
                    DriveAccountLsdirCache.fid,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.name,
                    DriveAccountLsdirCache.size,
                    DriveAccountLsdirCache.updated_at_remote,
                    DriveAccountLsdirCache.created_at,
                    DriveAccountLsdirCache.updated_at,
                )
                .where(
                    DriveAccountLsdirCache.account_id.in_(targets.acc_ids),
                    DriveAccountLsdirCache.is_dir.is_(False),
                    DriveAccountLsdirCache.id > last_cache_id,
                )
                .order_by(DriveAccountLsdirCache.id.asc())
                .limit(5000)
            )
            .all()
        )
        if not batch_rows:
            break
        last_cache_id = int(batch_rows[-1][0])
        for _rid, row_aid, row_drive_type, row_fid, full_path, name, size, updated_at_remote, created_at, updated_at in batch_rows:
            aid_int = int(row_aid)
            fp = str(full_path or "")
            norm_fp = "/" + fp.replace("\\", "/").strip("/") if fp.strip("/") else "/"
            cached_paths_by_acc.setdefault(aid_int, set()).add(norm_fp.lower())
            if is_staging_path(norm_fp) or is_excluded_path(norm_fp, custom_redundant_root=custom_redundant_by_acc.get(aid_int)):
                continue
            fn = str(name or posixpath.basename(norm_fp)).strip()
            if rules := suffixes.get(aid_int):
                fn = posixpath.basename(strip_sync_fake_ext(norm_fp, rules, video_exts))
            ext = os.path.splitext(fn)[1].lower()
            if ext not in video_exts or ext == ".strm":
                continue
            work_matched = path_matches_work(norm_fp, work_tokens)
            if not work_matched and is_movie_hint:
                sig = extract_sig(fn, full_path=norm_fp)
                if sig["episode"] is None and sig["period"] is None:
                    work_matched = any(
                        any(wt == mt or wt in mt or mt in wt for wt in work_tokens)
                        for mt in (sig.get("movie_titles") or ())
                    )
            if not work_matched:
                continue
            ep_key = derive_episode_key(fn, media_type=eff_media_type, taskname=taskname)
            size_int = int(size) if size is not None and not isinstance(size, bool) and int(size) >= 0 else None
            q_info = parse_media_quality(fn, file_size=size_int)
            acc_name_s, acc_drive_s = targets.acc_info_by_id.get(aid_int, ("", ""))
            if updated_at_remote is not None:
                ingested = ensure_utc_dt(updated_at_remote)
            elif created_at is not None and updated_at is not None:
                c_dt, u_dt = ensure_utc_dt(created_at), ensure_utc_dt(updated_at)
                ingested = min(c_dt, u_dt) if (c_dt and u_dt) else (u_dt or c_dt)
            else:
                ingested = ensure_utc_dt(updated_at or created_at)
            add_meta(
                meta_cls(
                    ep_key=ep_key,
                    file_name=fn,
                    size=size_int,
                    resolution_rank=q_info.rank,
                    hdr_tag=q_info.hdr_tag,
                    full_path=norm_fp,
                    fid=str(row_fid or "").strip(),
                    account_id=aid_int,
                    account_name=acc_name_s,
                    drive_type=str(row_drive_type or acc_drive_s or "").strip().lower(),
                    ingested_at=ingested,
                    quality_label=q_info.label,
                )
            )


def scan_monitor_records_for_detailed(
    db: Session,
    *,
    targets: DedupScanTargets,
    account_name: str | None,
    custom_redundant_by_acc: dict[int, Any],
    accounts_with_cache: set[int],
    cached_paths_by_acc: dict[int, set[str]],
    latest_cache_scan_by_acc: dict[int, datetime],
    work_tokens: list[str],
    tmdb_id: int | None,
    is_movie_hint: bool,
    taskname: str,
    video_exts: set[str] | frozenset[str],
    is_excluded_path: Callable[..., bool],
    path_matches_work: Callable[[str, list[str]], bool],
    extract_ver_part: Callable[[str], tuple[str, str]],
    ensure_utc_dt: Callable[[datetime | None], datetime | None],
    index_by_acc_path: dict[tuple[int | None, str], tuple[str, int]],
    result: dict[str, list[Any]],
    add_meta: Callable[[Any], None],
    meta_cls: type[Any],
) -> None:
    from app.services.dl302_strm import is_staging_path
    from app.services.drama_quality_policy import derive_episode_key, parse_media_quality

    grace_cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    target_acc_name = str(account_name or "").strip()
    mrows = db.execute(
        select(
            MonitorFileRecord.dest_path,
            MonitorFileRecord.identified_json,
            MonitorFileRecord.plan_json,
            MonitorFileRecord.fid,
            MonitorFileRecord.name,
            MonitorFileRecord.size,
            MonitorFileRecord.processed_at,
            MonitorFileRecord.created_at,
            MonitorFileRecord.updated_at,
            MonitorSource.source_type,
            MonitorSource.account_name,
        )
        .outerjoin(MonitorSource, MonitorFileRecord.source_id == MonitorSource.id)
        .where(MonitorFileRecord.status.in_(("applied", "organized", "done")))
        .order_by(MonitorFileRecord.id.desc())
        .limit(2000)
    ).all()

    for dest_path, identified_json, plan_json_raw, rec_fid, rec_name, rec_size, rec_proc_at, rec_created_at, rec_upd_at, src_type, src_acc_name in mrows:
        tp = str(dest_path or "").strip()
        if not tp:
            continue
        norm_tp = "/" + tp.replace("\\", "/").strip("/")
        if is_staging_path(norm_tp) or is_excluded_path(norm_tp):
            continue
        src_type_s = str(src_type or "account").strip().lower()
        plan_target_acc = ""
        if plan_json_raw:
            try:
                pj_obj = json.loads(plan_json_raw)
                if isinstance(pj_obj, dict):
                    plan_target_acc = str(pj_obj.get("target_account_name") or pj_obj.get("target_account") or "").strip()
            except (ValueError, TypeError) as exc:
                logger.debug("解析 MonitorFileRecord.plan_json 失败: %s", exc)
        raw_src_acc = str(src_acc_name or "").strip()
        src_acc_s = plan_target_acc or raw_src_acc
        is_cross_account_org = bool(plan_target_acc and raw_src_acc and plan_target_acc != raw_src_acc)
        if targets.target_acc_names:
            if src_type_s == "local" and not targets.local_target_dirs and "local" not in {x.lower() for x in targets.target_acc_names}:
                continue
            if src_type_s != "local" and src_acc_s and src_acc_s not in targets.target_acc_names:
                continue
        rec_aid: int | None = None
        rec_drive = "local" if src_type_s == "local" else ""
        if src_type_s == "local":
            if not Path(tp).is_file():
                continue
        else:
            rec_aid = targets.acc_name_to_id.get(src_acc_s)
            if rec_aid is None and target_acc_name:
                rec_aid = targets.acc_name_to_id.get(target_acc_name)
            if is_excluded_path(norm_tp, custom_redundant_root=custom_redundant_by_acc.get(rec_aid) if rec_aid is not None else None):
                continue
            if rec_aid is not None:
                aname_s, adrive_s = targets.acc_info_by_id.get(rec_aid, (src_acc_s, ""))
                src_acc_s, rec_drive = aname_s or src_acc_s, adrive_s
            if rec_aid is not None and rec_aid in accounts_with_cache:
                if norm_tp.lower() not in cached_paths_by_acc.get(rec_aid, set()):
                    rec_ts = ensure_utc_dt(rec_proc_at or rec_upd_at)
                    last_scan = latest_cache_scan_by_acc.get(rec_aid)
                    if not (rec_ts is not None and rec_ts >= grace_cutoff and (last_scan is None or rec_ts > last_scan)):
                        continue
        fn = posixpath.basename(norm_tp) or str(rec_name or "").strip()
        ext = os.path.splitext(fn)[1].lower()
        if ext not in video_exts or ext == ".strm":
            continue
        ident: dict[str, Any] = {}
        if identified_json:
            try:
                parsed_ident = json.loads(identified_json)
                if isinstance(parsed_ident, dict):
                    ident = parsed_ident
            except (ValueError, TypeError) as exc:
                logger.debug("解析 MonitorFileRecord.identified_json 失败: %s", exc)
        rec_tmdb_id, rec_title = ident.get("tmdb_id"), str(ident.get("title") or "")
        rec_media_type = str(ident.get("media_type") or "").strip().lower()
        sn, ep = ident.get("season"), ident.get("episode")
        tmdb_matched = bool(tmdb_id and int(tmdb_id) > 0 and rec_tmdb_id and int(rec_tmdb_id) == int(tmdb_id))
        if not (tmdb_matched or path_matches_work(norm_tp, work_tokens) or path_matches_work(rec_title, work_tokens)):
            continue
        rec_ingested = ensure_utc_dt(rec_proc_at or rec_created_at or rec_upd_at)
        existing_loc = index_by_acc_path.get((rec_aid, norm_tp.lower()))
        if existing_loc is not None:
            ex_key, ex_idx = existing_loc
            if rec_ingested is not None and ex_key in result and 0 <= ex_idx < len(result[ex_key]):
                cur = result[ex_key][ex_idx]
                result[ex_key][ex_idx] = meta_cls(
                    ep_key=cur.ep_key, file_name=cur.file_name, size=cur.size,
                    resolution_rank=cur.resolution_rank, hdr_tag=cur.hdr_tag, full_path=cur.full_path,
                    fid=cur.fid, account_id=cur.account_id, account_name=cur.account_name,
                    drive_type=cur.drive_type, ingested_at=rec_ingested, quality_label=cur.quality_label,
                )
            continue
        if is_movie_hint or rec_media_type == "movie":
            ep_key = "MOVIE"
        elif ep is not None:
            v_tag, p_tag = extract_ver_part(fn)
            suffix = (f":{p_tag}" if p_tag else "") + (f":{v_tag}" if v_tag else "")
            ep_key = f"S{1 if sn is None else int(sn):02d}E{int(ep):02d}{suffix}"
        else:
            ep_key = derive_episode_key(fn, media_type="tv", taskname=taskname)
        size_int = int(rec_size) if rec_size is not None and not isinstance(rec_size, bool) and int(rec_size) > 0 else None
        q_info = parse_media_quality(fn, file_size=size_int)
        raw_rec_fid = str(rec_fid or "").strip()
        eff_rec_fid = "" if is_cross_account_org else (norm_tp if (rec_drive in ("baidu", "local") or (raw_rec_fid.startswith("/") and raw_rec_fid != norm_tp)) else raw_rec_fid)
        add_meta(
            meta_cls(
                ep_key=ep_key, file_name=fn, size=size_int, resolution_rank=q_info.rank,
                hdr_tag=q_info.hdr_tag, full_path=norm_tp, fid=eff_rec_fid,
                account_id=rec_aid, account_name=src_acc_s, drive_type=rec_drive,
                ingested_at=rec_ingested, quality_label=q_info.label,
            )
        )
