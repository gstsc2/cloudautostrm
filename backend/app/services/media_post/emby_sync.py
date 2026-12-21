"""Issue #15 Emby/Jellyfin 同步闭环辅助模块：路径映射告警、全新作品库刷新兜底与三端删除直删条目。"""

from __future__ import annotations

import logging
import posixpath
import re
import threading
import time
from typing import Any, Sequence

from app.models.media_post import ExternalMediaTarget
from app.services.coordinate_broker import (
    folder_locations, selected_virtual_folders, _norm_path, path_matches_location as _path_matches_location, precheck_media_refresh, safe_reason,
)
from app.services.media_post.drivers.emby import Emby

logger = logging.getLogger(__name__)

_VF_CACHE_LOCK = threading.Lock()
_VF_CACHE_TTL_SEC = 300.0
_VF_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}

_NEW_WORK_COOLDOWN_LOCK = threading.Lock()
_NEW_WORK_COOLDOWN_SEC = 30.0
_NEW_WORK_COOLDOWN: dict[tuple[str, str], float] = {}
_TRAILING_SCANS: dict[tuple[str, str], threading.Event] = {}
_MAX_WORK_CHECKS = 20
_SEASON_DIR = re.compile(r"(?:season\s*\d+|s\d{1,2}|specials|第\s*\d+\s*季)", re.I)


def cancel_pending_emby_scans() -> None:
    with _NEW_WORK_COOLDOWN_LOCK:
        for stop in _TRAILING_SCANS.values():
            stop.set()
        _TRAILING_SCANS.clear()
        _NEW_WORK_COOLDOWN.clear()


def clear_emby_sync_caches_for_tests() -> None:
    """隔离测试前清空进程内 VirtualFolders 缓存与新剧刷库防抖冷却。"""
    with _VF_CACHE_LOCK:
        _VF_CACHE.clear()
    cancel_pending_emby_scans()


def get_cached_emby_virtual_folders(
    url: str, token: str, *, force_refresh: bool = False, timeout: float = 5.0,
) -> list[dict[str, Any]] | None:
    """Cache successful responses only. A clean empty list is distinct from a failed request."""
    base = str(url or "").strip().rstrip("/")
    tok = str(token or "").strip()
    if not base or not tok:
        return None
    key = (base, tok)
    if not force_refresh:
        with _VF_CACHE_LOCK:
            cached = _VF_CACHE.get(key)
            if cached is not None and time.monotonic() < cached[0]:
                return list(cached[1])
    plugin = Emby(url=base, token=tok, probe=False)
    try:
        # list_virtual_folders() collapses HTTP errors into [], so read the status here.
        resp = plugin._emby_request("GET", "/Library/VirtualFolders", headers=plugin._auth_headers(), timeout=timeout)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        rows = payload.get("Items") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return None
        folders = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("Locations"), list):
                return None
            if any(not isinstance(p, str) or not p.strip() for p in row["Locations"]):
                return None
            folders.append({
                "id": str(row.get("ItemId") or row.get("Id") or ""), "name": str(row.get("Name") or ""),
                "type": str(row.get("CollectionType") or ""), "paths": row["Locations"],
            })
    except Exception as exc:
        logger.debug("VirtualFolders unavailable: %s", safe_reason(exc))
        return None
    with _VF_CACHE_LOCK:
        _VF_CACHE[key] = (time.monotonic() + _VF_CACHE_TTL_SEC, list(folders))
    return folders


def check_emby_mapping_warning(
    url: str,
    token: str,
    mapped_paths: Sequence[str],
    *,
    path_prefix: Any = None,
    strm_path_map: Any = None,
    strm_root_dir: str | None = None,
    virtual_folders: list[dict[str, Any]] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """核验即将发往 Emby 的映射路径是否落入 Emby VirtualFolders，杜绝 path_prefix 为空静默 204 假绿。"""
    folders = virtual_folders if virtual_folders is not None else get_cached_emby_virtual_folders(url, token)
    target = ExternalMediaTarget(kind="emby", path_prefix=path_prefix, extra_config_json={"strm_path_map": strm_path_map})
    result = precheck_media_refresh(target, list(mapped_paths or []), virtual_folders=folders)
    return result.reason or None, folders or []


def _scan(plugin: Emby, lid: str) -> bool:
    if not lid:
        return plugin.refresh_library_root()
    return (getattr(plugin, "scan_library", None) or plugin.refresh)(lid)


def _scan_or_defer(url: str, plugin: Emby, lid: str) -> bool | None:
    """Reserve the next scan under the lock. None means another job owns this cooldown."""
    from app.services.background_jobs import background_job_manager

    key = (url.strip().rstrip("/"), lid)
    with _NEW_WORK_COOLDOWN_LOCK:
        if background_job_manager.is_shutting_down():
            return False
        if key in _TRAILING_SCANS:
            return None
        now = time.monotonic()
        deadline = _NEW_WORK_COOLDOWN.get(key, 0.0)
        if now >= deadline:
            _NEW_WORK_COOLDOWN[key] = now + _NEW_WORK_COOLDOWN_SEC
        else:
            stop = _TRAILING_SCANS[key] = threading.Event()
    if now >= deadline:
        return _scan(plugin, lid)

    def release() -> None:
        with _NEW_WORK_COOLDOWN_LOCK:
            if _TRAILING_SCANS.get(key) is stop:
                del _TRAILING_SCANS[key]

    def trailing(_ctx: Any) -> None:
        try:
            if stop.wait(max(0, deadline - time.monotonic())):
                return
            with _NEW_WORK_COOLDOWN_LOCK:
                if stop.is_set() or _TRAILING_SCANS.get(key) is not stop:
                    return
                del _TRAILING_SCANS[key]
                _NEW_WORK_COOLDOWN[key] = time.monotonic() + _NEW_WORK_COOLDOWN_SEC
            if not stop.is_set() and not background_job_manager.is_shutting_down():
                _scan(plugin, lid)
        finally:
            release()

    try:
        background_job_manager.submit(
            "emby_trailing_scan", trailing, name="Emby 新作品延迟刷库",
            cancel_event=stop, on_cancel=release, max_concurrency=1,
        )
    except Exception as exc:
        release()
        logger.warning("Emby trailing scan submission failed: %s", safe_reason(exc))
        return False
    return None


def _work_dir(raw: str) -> str:
    path = _norm_path(raw)
    if path.lower().endswith(".strm"):
        path = posixpath.dirname(path)
    if _SEASON_DIR.fullmatch(posixpath.basename(path)):
        path = posixpath.dirname(path)
    return _norm_path(path)


def ensure_emby_new_work_indexed(
    url: str,
    token: str,
    mapped_created_dirs: Sequence[str],
    *,
    virtual_folders: list[dict[str, Any]] | None = None,
    library_id_or_path: str = "",
    mapping_warning: str | None = None,
) -> dict[str, Any]:
    """全新作品目录首次入库保护：当 Emby 中尚未建立 Series/Movie 时，自动补发对应媒体库 Refresh（30s 防抖）。"""
    result: dict[str, Any] = {"checked": 0, "missing_dirs": [], "triggered": False, "library_ids": [], "mode": "none"}
    if mapping_warning or not mapped_created_dirs or not url or not token:
        return result

    plugin = Emby(url=str(url).strip(), token=str(token).strip(), probe=False)
    works: dict[str, str] = {}
    for raw in mapped_created_dirs:
        path = _work_dir(raw)
        if path:
            works.setdefault(path.casefold(), path)
    if not works:
        return result
    folders = virtual_folders if virtual_folders is not None else get_cached_emby_virtual_folders(url, token)
    fallback = [s.strip() for s in re.split("[;,]", library_id_or_path or "") if s.strip()]
    pending: dict[str, None] = {}
    for path in works.values():
        ids = []
        for folder in folders or []:
            lid = str(folder.get("id") or "").strip()
            if lid and any(_path_matches_location(path, loc) for loc in folder.get("paths") or []):
                ids.append(lid)
        ids = ids or fallback or [""]
        if all(lid in pending for lid in ids):
            continue
        if len(works) <= _MAX_WORK_CHECKS:
            result["checked"] += 1
            if plugin.has_media_at_path(path) is not False:
                continue
            result["missing_dirs"].append(path)
        pending.update(dict.fromkeys(ids))

    # A root scan covers all libraries, including paths with no matching VirtualFolder.
    if "" in pending:
        pending = {"": None}
    for lid in pending:
        scanned = _scan_or_defer(url, plugin, lid)
        if scanned:
            result["triggered"] = True
            result["mode"] = "library_item_refresh" if lid else "full_library_refresh"
            if lid:
                result["library_ids"].append(lid)
        elif scanned is None:
            result["deferred"] = True
            if not result["triggered"]:
                result["mode"] = "cooldown_skipped"
        elif not result["triggered"]:
            result["mode"] = "failed"
    return result


def _allowed_locations(url, token, library):
    if not str(library or "").strip():
        return None
    return folder_locations(selected_virtual_folders(get_cached_emby_virtual_folders(url, token), library))


def delete_emby_items_for_strm_paths(
    url: str,
    token: str,
    deleted_strm_paths: Sequence[str],
    *,
    strm_root_dir: str | None = None,
    path_prefix: Any = None,
    strm_path_map: Any = None,
    apply_mapping_fn: Any = None,
    library_id_or_path=None,
) -> dict[str, Any]:
    """三端删除联动 Emby：把本地已删 .strm 精确映射为 Emby 路径后执行 DELETE /emby/Items/{id}。"""
    summary: dict[str, Any] = {
        "attempted": 0,
        "deleted_ids": [],
        "deleted_count": 0,
        "matched_paths": [],
        "permission_denied": False,
        "errors": [],
    }
    if not url or not token or not deleted_strm_paths:
        return summary

    from .emby_paths import missing_local, retry_missing_parent
    local = {}
    allowed = _allowed_locations(url, token, library_id_or_path)
    for raw_p in deleted_strm_paths:
        if not _norm_path(raw_p) or ".." in _norm_path(raw_p).split("/"):
            continue
        mp = (
            apply_mapping_fn(
                raw_p,
                strm_root_dir=strm_root_dir,
                path_prefix=path_prefix,
                strm_path_map=strm_path_map,
            )
            if callable(apply_mapping_fn)
            else _norm_path(raw_p)
        )
        if mp and mp.lower().endswith(".strm") and (allowed is None or any(_path_matches_location(mp, loc) for loc in allowed)):
            local[mp] = raw_p if local.get(mp, raw_p) == raw_p else None

    mapped_strms = [key for key, value in local.items() if value]
    if not mapped_strms:
        return summary

    plugin = Emby(url=str(url).strip(), token=str(token).strip(), probe=False)
    # The driver accepts at most 100 paths per call. Stop immediately on a permission failure.
    for start in range(0, len(mapped_strms), 100):
        batch = mapped_strms[start:start + 100]
        options = {}
        if strm_root_dir:
            options["still_missing"] = lambda key: missing_local(strm_root_dir, local[key])
            options["retry"] = lambda key, send: retry_missing_parent(strm_root_dir, local[key], send)
        res = plugin.delete_items_by_paths(batch, **options)
        summary["attempted"] += len(batch)
        summary["deleted_count"] += int(res.get("deleted_count") or 0)
        for field in ("deleted_ids", "matched_paths", "errors"):
            summary[field].extend(res.get(field) or [])
        if res.get("permission_denied"):
            summary["permission_denied"] = True
            break
    summary["errors"] = summary["errors"][:10]
    return summary



def _season_parent_dir(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "\\" in text:
        from pathlib import PureWindowsPath
        p = PureWindowsPath(text)
        if _SEASON_DIR.fullmatch(p.name):
            parent = str(p.parent)
            return parent if parent and parent != text else ""
        return ""
    trimmed = text.rstrip("/")
    if not trimmed:
        return ""
    if _SEASON_DIR.fullmatch(posixpath.basename(trimmed)):
        parent = posixpath.dirname(trimmed)
        return parent if parent and parent != trimmed else ""
    return ""


def delete_emby_dead_items_for_dirs(url, token, deleted_dirs, *, strm_root_dir, path_prefix=None,
                                    strm_path_map=None, sync_safe=False, verify=None, library_id_or_path=None):
    """Delete only exact Series/Movie directory matches after a successful guarded refresh."""
    from app.services.coordinate_broker import apply_strm_path_mapping
    from .emby_paths import missing_local

    summary = {"deleted_count": 0, "deleted_ids": [], "errors": []}
    if not sync_safe or not verify or not url or not token:
        return summary
    remaining = verify()
    if not remaining:
        return summary
    allowed = _allowed_locations(url, token, library_id_or_path)
    candidates: list[str] = []
    seen_candidates: set[str] = set()
    for raw in deleted_dirs:
        if not raw:
            continue
        raw_s = str(raw)
        if raw_s not in seen_candidates:
            seen_candidates.add(raw_s)
            candidates.append(raw_s)
        parent = _season_parent_dir(raw_s)
        if parent and parent not in seen_candidates and missing_local(strm_root_dir, parent):
            seen_candidates.add(parent)
            candidates.append(parent)
    local = {}
    for raw in candidates:
        mapped = apply_strm_path_mapping(raw, strm_root_dir=strm_root_dir,
                                         path_prefix=path_prefix, strm_path_map=strm_path_map)
        if mapped and mapped != "/" and ".." not in mapped.split("/"):
            if allowed is None or any(_path_matches_location(mapped, loc) for loc in allowed):
                local[mapped] = raw if local.get(mapped, raw) == raw else None
    local = {k: v for k, v in local.items() if v and missing_local(strm_root_dir, v)}
    # Apply before chunking. Reject >=50% loss (at least 10 previous entries) or >10 directories.
    from app.services.dl302_strm_parts.prune_safety import cliff
    if not local or len(local) > 10 or cliff(remaining + len(local), remaining):
        return summary
    plugin = Emby(url=url, token=token, probe=False)
    for start in range(0, len(local), 100):
        result = plugin.delete_items_by_paths(list(local)[start:start+100], directory=True,
            still_missing=lambda key: missing_local(strm_root_dir, local[key]) and verify())
        summary["deleted_count"] += result["deleted_count"]
        for field in ("deleted_ids", "errors"):
            summary[field].extend(result[field])
        if result["permission_denied"]:
            break
    return summary
