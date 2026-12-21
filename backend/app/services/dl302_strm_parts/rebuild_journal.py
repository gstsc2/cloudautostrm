"""In-process STRM journal. Only the final file operation shares a lock with incremental edits."""

from __future__ import annotations

import threading
from pathlib import Path

_guard = threading.Lock()
_active_roots: dict[str, set[str]] = {}  # root -> deleted directory prefixes
# Root-qualified keys keep two independent output trees isolated.
_DELETED_DURING_FULL_REBUILD: set[str] = set()
_ADDED_DURING_FULL_REBUILD: set[str] = set()
_added_hashes: dict[str, str] = {}
_path_locks = tuple(threading.Lock() for _ in range(256))


def path_lock(safe_rel: str):
    return _path_locks[hash(safe_rel) % len(_path_locks)]


def _clear_locked(root_key: str) -> None:
    prefix = root_key + "\0"
    for entries in (_DELETED_DURING_FULL_REBUILD, _ADDED_DURING_FULL_REBUILD):
        for key in [k for k in entries if k.startswith(prefix)]:
            entries.remove(key)
            _added_hashes.pop(key, None)


def begin(root_key: str) -> None:
    with _guard:
        _clear_locked(root_key)
        _active_roots[root_key] = set()


def finish(root_key: str) -> None:
    with _guard:
        if _active_roots.pop(root_key, None) is not None:
            _clear_locked(root_key)


def record_directory_delete(root_key: str, prefix: str) -> None:
    # A queued child may have no file or manifest row yet.
    with _guard:
        if root_key in _active_roots:
            _active_roots[root_key].add(prefix)


def is_full_strm_rebuild_active(root_key: str | None = None) -> bool:
    with _guard:
        return bool(_active_roots) if root_key is None else root_key in _active_roots


def _key(root_key: str | None, safe_rel: str) -> str | None:
    if root_key is None and len(_active_roots) == 1:
        root_key = next(iter(_active_roots))
    if root_key is None or root_key not in _active_roots:
        return None
    return root_key + "\0" + safe_rel


def record_strm_deleted_during_full_rebuild(safe_rel: str, *, root_key: str | None = None) -> None:
    with _guard:
        key = _key(root_key, safe_rel)
        if key is not None:
            _ADDED_DURING_FULL_REBUILD.discard(key)
            _added_hashes.pop(key, None)
            _DELETED_DURING_FULL_REBUILD.add(key)


def record_strm_added_during_full_rebuild(
    safe_rel: str, *, root_key: str | None = None, url_hash: str = "",
) -> None:
    with _guard:
        key = _key(root_key, safe_rel)
        if key is not None:
            _DELETED_DURING_FULL_REBUILD.discard(key)
            _ADDED_DURING_FULL_REBUILD.add(key)
            _added_hashes[key] = url_hash


def touched(root: Path, safe_rel: str) -> bool:
    """A stale snapshot may neither recreate a deletion nor overwrite a newer URL."""
    with _guard:
        if not _active_roots:
            return False
        root_key = root.as_posix()
        prefixes = _active_roots.get(root_key)
        if prefixes is None:
            return False
        if prefixes:
            parent = safe_rel.rpartition("/")[0]
            while parent:
                if parent + "/" in prefixes:
                    return True
                parent = parent.rpartition("/")[0]
        key = root_key + "\0" + safe_rel
        return key in _DELETED_DURING_FULL_REBUILD or key in _ADDED_DURING_FULL_REBUILD


def snapshot(root: Path) -> tuple[set[str], dict[str, str]]:
    prefix = root.as_posix() + "\0"
    with _guard:
        deleted = {k[len(prefix):] for k in _DELETED_DURING_FULL_REBUILD if k.startswith(prefix)}
        added = {k[len(prefix):]: h for k, h in _added_hashes.items() if k.startswith(prefix)}
        return deleted, added
