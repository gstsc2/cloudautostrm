"""Cold library lookups scoped to one account and one task's paths or titles."""
from __future__ import annotations

from collections import defaultdict
import posixpath
import re

from sqlalchemy import func, literal, or_, select, union_all

from app.core.path_utils import escape_like
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.library_episode_dedup import _VIDEO_EXTS, _norm_title

_GENERIC_SAVE_DIR_TOKENS = {"转存目录", "媒体库", "待整理", "电视剧", "电影", "综艺", "动漫", "未分类", "media", "video", "downloads"}


def path_anchor(value):
    path = str(value or "").strip().replace("\\", "/").rstrip("/")
    if not path or any(part in {".", ".."} for part in path.split("/")):
        return None
    return path


def title_candidates(task, tmdb_payload, savepath):
    yield str(getattr(task, "taskname", "") or "")
    if isinstance(tmdb_payload, dict):
        for key in ("name", "original_name", "title", "original_title"):
            value = tmdb_payload.get(key)
            if isinstance(value, str) and value.strip():
                yield value.strip()
    if savepath:
        base = posixpath.basename(savepath)
        if base.lower() not in _GENERIC_SAVE_DIR_TOKENS:
            yield base


def _extract_task_sql_search_anchors(task, tmdb_payload):
    """Use the longest word, or an ordered subsequence for titles such as 9-1-1."""
    path = path_anchor(getattr(task, "savepath", None))
    patterns = []
    unfilterable = False
    for title in title_candidates(task, tmdb_payload, path):
        cleaned = re.sub(r"[（(][^）)]{0,24}[）)]", " ", title)
        parts = [p for p in re.split(r"[\s._\-·:：,，!！?？/\\\[\]【】《》()（）]+", cleaned.lower()) if len(p) >= 2]
        if parts:
            pattern = "%" + escape_like(max(parts, key=len)) + "%"
        else:
            norm = _norm_title(title)
            if len(norm) < 2:
                continue
            if len(norm) > 12:
                unfilterable = True
                continue
            pattern = "%" + "%".join(escape_like(ch) for ch in norm) + "%"
        if pattern not in patterns:
            patterns.append(pattern)
    return path, patterns, unfilterable


def _monitor_roots(db, names):
    roots = defaultdict(list)
    if names:
        rows = db.execute(
            select(MonitorSource.account_name, MonitorSource.dir_path, MonitorOrganizeTask.target_root)
            .join(MonitorOrganizeTask, MonitorOrganizeTask.source_id == MonitorSource.id)
            .where(MonitorSource.source_type == "account", MonitorSource.account_name.in_(names))
        )
        for name, source, target in rows:
            root = path_anchor(target)
            parent = path_anchor(source) if source.strip() != "/" else ""
            if root and parent is not None:
                roots[name].append((parent, root))
    return roots


def _sole_cached_account(db):
    # Legacy standalone libraries without DriveAccount rows: two bounded index seeks.
    first = db.scalar(select(Cache.account_id).order_by(Cache.account_id).limit(1))
    last = db.scalar(select(Cache.account_id).order_by(Cache.account_id.desc()).limit(1))
    return first if first == last else None


def _query(scope, index, sqlite):
    aid, path, patterns = scope
    fp = Cache.full_path
    stmt = select(literal(index), Cache.account_id, fp, Cache.name, Cache.scanned_at).where(
        Cache.account_id == aid, Cache.is_dir.is_(False)
    )
    if path:
        if sqlite:
            stmt = stmt.where(fp >= path + "/", fp < path + "0")
        stmt = stmt.where(fp.like(escape_like(path) + "/%", escape="\\"))
    if patterns:
        stmt = stmt.where(or_(*(func.lower(fp).like(pat, escape="\\") for pat in patterns)))
    return stmt


def task_payload(task, tmdb_payload_map):
    tid = getattr(task, "tmdb_id", None)
    if not isinstance(tmdb_payload_map, dict) or tid is None:
        return None
    media = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower()
    return tmdb_payload_map.get((media, int(tid))) or tmdb_payload_map.get(("tv", int(tid)))


def cold_rows(db, tasks, linked, tmdb_payload_map=None, *, timestamps=None):
    if not tasks:
        return {}, {}, set()
    accounts = {name.strip(): aid for aid, name in db.execute(select(DriveAccount.id, DriveAccount.name)) if name}
    sole = next(iter(accounts.values())) if len(accounts) == 1 else None
    if not accounts and any(not getattr(t, "account_name", None) and path_anchor(getattr(t, "savepath", None)) for t in tasks):
        sole = _sole_cached_account(db)
    names = {str(getattr(t, "account_name", "") or "").strip() for t in tasks}
    monitors = _monitor_roots(db, names.intersection(accounts))
    groups = defaultdict(set)
    result, unverified = {}, set()
    for task in tasks:
        key = id(task)
        name = str(getattr(task, "account_name", "") or "").strip()
        aid = accounts.get(name) if name else sole
        path, patterns, unfilterable = _extract_task_sql_search_anchors(task, task_payload(task, tmdb_payload_map))
        if not aid or aid < 1 or (not path and (not patterns or unfilterable)):
            unverified.add(key)
            continue
        result[key] = {}
        if unfilterable:
            unverified.add(key)
        if path:  # Tier A: exact source prefix.
            groups[aid, path, ()].add(key)
        if patterns:
            # Tier B: monitored destinations. Tier C: manual moves if no rule covers this source.
            roots = {root for parent, root in monitors[name] if path and (path == parent or path.startswith(parent + "/"))}
            if not roots and not unfilterable:
                roots.add(None)
            for root in roots:
                groups[aid, root, tuple(patterns)].add(key)
        for target, prefix in linked.get(getattr(task, "task_uid", None), ()):
            if prefix:
                groups[target, prefix, ()].add(key)
            elif patterns and not unfilterable:
                groups[target, None, tuple(patterns)].add(key)
            else:
                unverified.add(key)

    # Label each arm so that overlapping tasks never inherit another task's matches.
    scopes = list(groups)
    sqlite = db.get_bind().dialect.name == "sqlite"
    for offset in range(0, len(scopes), 40):
        chunk = scopes[offset:offset + 40]
        stmt = union_all(*(_query(scope, i, sqlite) for i, scope in enumerate(chunk)))
        for index, aid, full, filename, stamp in db.execute(stmt):
            if timestamps is not None:
                timestamps[aid, full] = stamp
            filename = filename or posixpath.basename(full)
            if posixpath.splitext(filename)[1].lower() in _VIDEO_EXTS:
                for key in groups[chunk[index]]:
                    result[key][aid, full, filename] = None
    return {key: list(rows) for key, rows in result.items()}, accounts, unverified
