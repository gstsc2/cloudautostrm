"""Bounded, read-only enumeration. Only a complete live tree may authorize pruning."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from sqlalchemy import select

from app.db.session import session_scope
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.services.drive_account_lsdir_cache import normalize_lsdir_items
from app.services.drive_provider_service import _create_adapter, _load_account_snapshot
from app.services.lsdir_engine.cache_versions import descendants, real_path
from app.services.lsdir_engine.cliff_guard import has_valid_listing_item_keys
from app.services.lsdir_engine.profiles import get_drive_scan_profile
from app.services.lsdir_engine.scan_checkpoint_state import _walk_directory

from .config_store import safe_segment

MAX_ITEMS = 100_000
MAX_DEPTH = 40
MAX_PAGES = 10_000


def cached_files(source, check):
    """A single fresh row does not make its siblings fresh. Never prune from this view."""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)
    base = source["cloud_path"]
    query = select(Cache.id, real_path().label("full_path"), Cache.name, Cache.fid, Cache.size,
                   Cache.pick_code, Cache.updated_at_remote, Cache.scanned_at, Cache.is_dir).where(
        Cache.account_id == source["account_id"])
    if base != "/":
        query = query.where(descendants(base))
    cursor, count, files = 0, 0, []
    while True:
        check()
        with session_scope(auto_commit=False) as db:
            rows = db.execute(query.where(Cache.id > cursor).order_by(Cache.id).limit(1000)).mappings().all()
        if not rows:
            return files
        for row in rows:
            if (not row["scanned_at"] or row["scanned_at"].replace(tzinfo=None) < cutoff
                    or not row["full_path"].startswith(base.rstrip("/") + "/")
                    or not row["fid"] or PurePosixPath(row["full_path"]).name != row["name"]):
                return []
            if not row["is_dir"]:
                files.append(dict(row))
        count += len(rows)
        if count > MAX_ITEMS:
            raise ValueError("音乐文件太多，请分成较小的目录。")
        cursor = rows[-1]["id"]


def live_files(adapter, source, check):
    """Resolve the exact path from the account root and reject incomplete pages."""
    pages = count = 0

    def children(parent):
        nonlocal pages, count
        cursor = None
        seen, rows = set(), []
        while True:
            check()
            pages += 1
            if pages > MAX_PAGES:
                raise ValueError("网盘目录太多，请缩小扫描范围。")
            page = adapter.list_directory_page(parent, cursor=cursor, limit=500)
            count += len(page.items)
            if page.raw_code or page.truncated or count > MAX_ITEMS:
                raise ValueError("未能完整读取网盘目录。")
            for item in page.items:
                fid = str(item.get("fid") or "").strip()
                kind = next((item[k] for k in ("is_dir", "dir", "is_folder", "folder", "isFolder")
                             if item.get(k) is not None), None)
                if (not fid or fid in seen or not has_valid_listing_item_keys(item) or item.get("type_unknown")
                        or str(kind).lower() not in {"1", "0", "true", "false", "yes", "no", "dir", "folder", "file"}):
                    raise ValueError("网盘返回了不完整的文件信息。")
                seen.add(fid)
                rows.append(item)
            if page.terminal:
                if page.next_cursor or (page.total_hint is not None and len(rows) != page.total_hint):
                    raise ValueError("网盘返回的文件数量不一致。")
                return rows
            if not page.items or not page.next_cursor or cursor == page.next_cursor:
                raise ValueError("网盘未能列出剩余文件。")
            cursor = page.next_cursor

    cloud = source["cloud_path"]
    root = str(get_drive_scan_profile(adapter.DRIVE_TYPE).root_fid or "0")
    start = root if cloud == "/" else _walk_directory(root, cloud, adapter.DRIVE_TYPE, children)
    if not start:
        raise ValueError("未找到所选的音乐目录。")
    stack, visited, files = [(start, cloud, 0)], set(), []
    complete = True
    while stack:
        parent, path, depth = stack.pop()
        if parent in visited or depth > MAX_DEPTH:
            raise ValueError("目录重复或层级过深，请缩小扫描范围。")
        visited.add(parent)
        rows = children(parent)
        items = normalize_lsdir_items(path, rows)
        if len(items) != len(rows):
            raise ValueError("部分文件信息缺失，已停止本次扫描。")
        if not items:
            complete = False
        for row in items:
            if not safe_segment(row["name"]):
                raise ValueError("部分网盘文件名无法安全保存。")
            if row["is_dir"]:
                stack.append((row["fid"], row["full_path"], depth + 1))
            else:
                files.append(row)
    return files, complete


def scan_source(source, *, live, check):
    if not live:
        files = cached_files(source, check)
        if files:
            return files, False
    adapter = _create_adapter(_load_account_snapshot(source["account_id"]))
    return live_files(adapter, source, check)


def relative_file(source, row):
    path = PurePosixPath(row["full_path"]).relative_to(source["cloud_path"])
    if len(path.parts) > MAX_DEPTH + 1 or not all(safe_segment(s) for s in path.parts):
        raise ValueError("音乐目录中的文件路径不安全。")
    return PurePosixPath(source["subdir_name"]) / path
