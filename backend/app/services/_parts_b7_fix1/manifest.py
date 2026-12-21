"""Canonical deletion snapshots. No user-provided path list is trusted on execution."""
from hashlib import sha256
from contextvars import ContextVar
from weakref import ref
import json
import os
from pathlib import Path
import secrets
import stat

from app.core.errors import ApiError, bad_request, conflict
from app.services.monitor_organize.local_adapter import _rename_exclusive, check_parents

MAX_FILES = 5000
MAX_PREVIEW_PROOF_ITEMS = 5000


class ProofLimitExceeded(ApiError):
    def __init__(self):
        super().__init__("VALIDATION_ERROR", f"目录超过 {MAX_PREVIEW_PROOF_ITEMS} 项，预览已截断，请缩小范围重新预览")


def digest(*values):
    result = sha256()
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    for chunk in encoder.iterencode(values):
        result.update(chunk.encode())
    return result.hexdigest()


def require_preview(expected, actual, truncated=False):
    if truncated:
        raise bad_request("VALIDATION_ERROR", "目录超过 5000 个文件，预览已截断，请缩小范围重新预览")
    if not expected or expected != actual:
        raise bad_request("VALIDATION_ERROR", "删除目标或文件身份已变化，请重新预览")


def _identity(path):
    st = path.lstat()
    if not st.st_ino or getattr(path, "is_junction", lambda: False)():
        raise ValueError("无法确认目录项身份")
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _walk(path):
    before = _identity(path)
    yield path, before
    if stat.S_ISDIR(before[2]):
        with os.scandir(path) as children:
            names = sorted(child.name for child in children)
        for name in names:
            yield from _walk(path / name)
        if _identity(path) != before:
            raise ValueError("扫描期间目录已改变")


def local_snapshot(items, root=None):
    files = size = dirs = 0
    non_empty = truncated = False
    entries = []
    per_target = {}
    try:
        for item in items:
            path = Path(str(item.get("path") or item.get("target_path") or ""))
            if not path.is_absolute() or path in per_target:
                raise ValueError("本地路径无效或重复")
            check_parents(path, root)
            if root and (path == root or not path.parent.resolve().is_relative_to(root)):
                raise ValueError("禁止删除授权根目录或外部文件")
            if any(p in path.parents or path in p.parents for p in per_target):
                raise ValueError("请勿同时选择目录和其子项")
            start = len(entries)
            for child, identity in _walk(path):
                is_dir = stat.S_ISDIR(identity[2])
                if child == path:
                    if is_dir != bool(item.get("is_dir")):
                        raise ValueError("文件类型已改变")
                    dirs += int(is_dir)
                else:
                    non_empty = True
                if not is_dir:
                    if files == MAX_FILES:
                        truncated = True
                        break
                    files += 1
                    size += identity[3]
                entries.append((child.as_posix(), identity))
            per_target[path] = {Path(name).relative_to(path).as_posix(): identity for name, identity in entries[start:]}
            if truncated:
                break
    except (OSError, ValueError, RecursionError) as exc:
        raise bad_request("VALIDATION_ERROR", f"无法确认本地删除目标，请重新预览：{exc}") from exc
    return dict(dir_count=dirs, recursive_file_count=files, recursive_total_bytes=size,
                has_non_empty_dir=non_empty, truncated=truncated,
                preview_token=digest("local", entries, truncated)), per_target


def check_local_batch(items, root, preview_token, truncated):
    snapshot, per_target = local_snapshot(items, root)
    require_preview(preview_token, snapshot["preview_token"], truncated or snapshot["truncated"])
    return per_target


def record_digest(mode, rows, links):
    fields = ("record_id", "run_id", "created_at", "source_id", "task_id", "file_record_id",
              "account_id", "account_name", "drive_type", "storage_kind", "origin_path", "target_path",
              "fid", "_db_fid", "file_size", "raw_status", "target_identity")
    return digest("records", mode, [[str(row.get("_created_at")), *(row.get(key) for key in fields)]
                                   for row in rows], links)


def cloud_digest(mode, account_id, items, links, sources=None):
    if max(len(items), len(links), len(sources or {})) > MAX_PREVIEW_PROOF_ITEMS:
        raise ProofLimitExceeded()
    return digest("cloud", mode, account_id, items, links, sources)


# Legacy in-process consumers can preview then execute in the same context.
# HTTP always supplies an explicit token (empty tokens fail closed).
_preview = ContextVar("organize_delete_preview", default=None)


def record_preview(db, mode, rows, links):
    token = record_digest(mode, rows, links)
    if mode != "record_only":
        _preview.set((ref(db.get_bind()), token))
    return token


def check_records(db, mode, rows, links, token):
    previous = _preview.get()
    _preview.set(None)
    if token is None and previous and previous[0]() is db.get_bind():
        token = previous[1]
    require_preview(token, record_digest(mode, rows, links))


def check_local_item(item, root, before):
    path = Path(item["path"])
    snapshot, current = local_snapshot([item], root)
    require_preview(before[path], current[path], snapshot["truncated"])
    return path


def remove_local_item(item, root, before):
    path = check_local_item(item, root, before)
    if item.get("is_dir"):
        remove_directory(path, root, before[path])
    else:
        path.unlink()


def remove_directory(path, root, authorized):
    """Only consume the verified manifest, never descendants discovered during removal."""
    isolated = path.with_name(".cas_rm." + secrets.token_hex(6))
    check_parents(path, root)
    if not _rename_exclusive(path, isolated):
        raise conflict("VALIDATION_ERROR", "无法在原卷隔离目录，请重新预览")
    try:
        seen = {}
        for child, identity in _walk(isolated):
            key = child.relative_to(isolated).as_posix()
            expected = authorized.get(key)
            # Renaming the root changes its POSIX ctime, not its contents or inode.
            if key == "." and os.name != "nt":
                expected = (*expected[:-1], identity[-1])
            if identity != expected:
                raise ValueError(f"目录项已变化：{key}")
            seen[key] = identity
        if seen.keys() != authorized.keys():
            raise ValueError("目录项缺失")

        # An earlier subtree may have changed while later subtrees were scanned.
        directories = [(isolated / key, identity) for key, identity in seen.items() if stat.S_ISDIR(identity[2])]
        if any(_identity(child) != expected for child, expected in directories):
            raise ValueError("隔离期间目录已变化")
        for key, expected in authorized.items():
            child = isolated / key
            if stat.S_ISDIR(expected[2]):
                continue
            check_parents(child, root)
            if _identity(child) != expected:
                raise ValueError(f"文件已变化：{key}")
            os.unlink(child)
        for child, expected in reversed(directories):
            check_parents(child, root)
            if _identity(child)[:3] != expected[:3]:
                raise ValueError("目录已被替换")
            os.rmdir(child)
    except (OSError, ValueError, RecursionError) as exc:
        try:
            check_parents(isolated, root)
            restored = _rename_exclusive(isolated, path)
        except OSError:
            restored = False
        retained = path if restored else isolated
        raise conflict("VALIDATION_ERROR", f"目录发生变化，已停止删除，剩余内容保留在 {retained}，请重新预览") from exc


def loaded_plans(db):
    """Snapshot already materialized ORM objects before populate_existing refreshes them."""
    from app.models.monitor_organize_run import MonitorOrganizePlanItem

    prior = _preview.get()
    if prior and prior[0]() is db.get_bind():
        return {}
    return {obj.id: _plan_key(obj) for obj in db.identity_map.values()
            if isinstance(obj, MonitorOrganizePlanItem) and "created_at" in vars(obj)}


def _plan_key(obj):
    return (obj.run_id, obj.created_at, obj.file_record_id, obj.fid, obj.origin_path, obj.target_dir, obj.target_name, obj.status)


def matches_loaded_cloud_plans(db, loaded, rows):
    from app.models.monitor_organize_run import MonitorOrganizePlanItem

    return all(r["storage_kind"] == "cloud" and r["source_kind"] == "monitor" and not r["file_record_id"]
               and r["raw_id"] in loaded
               and loaded[r["raw_id"]] == _plan_key(db.get(MonitorOrganizePlanItem, r["raw_id"])) for r in rows)


def recheck_records(bind, rows):
    """Re-read after waiting for the account lock. Release the connection before I/O."""
    from sqlalchemy.orm import Session
    from app.services.organize_records import _resolve_records_by_ids

    with Session(bind) as reader:
        current = _resolve_records_by_ids(reader, [row["record_id"] for row in rows])
        require_preview(record_digest("check", rows, {}), record_digest("check", current, {}))
