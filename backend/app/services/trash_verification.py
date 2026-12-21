"""Remote identity checks shared by interactive, detached and scheduled deletes."""
import json
import posixpath
from datetime import timezone
from functools import wraps
import hmac

from app.core.errors import ApiError, bad_request
from app.core.net_safety import scrub_sensitive_text
from app.extensions.adapters.base_adapter import parse_remote_timestamp_ms


class PartialTrashError(ApiError):
    """只向进程内调用者提供已经提交的隔离回执，保持对外错误协议。"""

    def __init__(self, message, confirmed):
        super().__init__(code="DRIVE_TRASH_FAILED", message=message, http_status=400)
        self.confirmed = tuple(dict(item) for item in confirmed)
        self.deleted_fids = [item["fid"] for item in self.confirmed]


def accepted(resp):
    if resp is True:
        return True
    if not isinstance(resp, dict) or not resp:
        return False
    code = resp.get("code")
    return (not isinstance(code, bool) and code in (None, 0, "0")
            and resp.get("status") in (None, 200, "200")
            and not resp.get("error") and not any(resp.get(k) is False for k in ("ok", "success", "state"))
            and (code is not None or resp.get("status") is not None
                 or any(resp.get(k) is True for k in ("ok", "success", "state"))))


def checked(resp):
    if not accepted(resp):
        message = (resp.get("message") or resp.get("msg")) if isinstance(resp, dict) else None
        raise RuntimeError(scrub_sensitive_text(str(message or "网盘未确认操作成功")))
    return resp if isinstance(resp, dict) else {}


def result_fid(resp):
    data = resp.get("data")
    payload = data if isinstance(data, dict) else resp
    return str(payload.get("fid") or payload.get("file_id") or payload.get("new_fid") or "").strip()


def move_to_trash(adapter, item, name, dest, parent_fid):
    fid = str(item["fid"])
    old = item["path"]
    dst = posixpath.join(dest, name)
    if (not name or name in (".", "..") or "/" in name or "\\" in name
            or len(dst) > 512 or len(old) > 512 or len(fid) > 128 or (fid.startswith("/") and len(dst) > 128)):
        raise ValueError("invalid or unrecordable trash target")
    if name != posixpath.basename(old):
        new = result_fid(checked(adapter.rename(fid, name)))
        if fid.startswith("/"):
            expected = posixpath.join(posixpath.dirname(old), name)
            if new != expected and lookup(adapter, [expected]).get(expected, (None,))[0] != expected:
                raise RuntimeError("unconfirmed rename")
            new = expected
        fid = new or fid
    receipt = checked(adapter.move_files([fid], parent_fid))
    return dst if fid.startswith("/") else result_fid(receipt) or fid


def _direct_lookup(adapter, paths):
    if not paths or not callable(getattr(adapter, "get_fids", None)):
        return {}
    rows = adapter.get_fids(list(dict.fromkeys(paths)))
    result = {}
    for item in rows or ():
        if not isinstance(item, dict) or isinstance(item.get("code"), bool) or item.get("code") not in (None, 0, "0"):
            continue
        path = item.get("file_path") or item.get("path") or item.get("full_path")
        fid = str(item.get("fid") or item.get("file_id") or item.get("fs_id") or "").strip()
        if path in paths and fid:
            if path in result and result[path] != (fid, item):
                raise ValueError("ambiguous remote identity")
            result[path] = (fid, item)
    return result


def guard_target(fid, root="0"):
    value = str(fid or "").strip().lower()
    if value in {"", "/", "root", "-11", "none", "null", str(root).lower()} or not value.strip("0"):
        raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法确认删除目标，禁止删除网盘根目录")


def browse_items(listing):
    data = listing.get("data") if isinstance(listing, dict) else None
    rows = data.get("list") if isinstance(data, dict) else None
    if (not accepted(listing) or not isinstance(rows, list) or listing.get("protocol_drift")
            or any(not isinstance(row, dict) for row in rows)):
        raise bad_request("DRIVE_TRASH_LIST_FAILED", "网盘未能返回文件列表，请稍后重试")
    return rows


def _listing_root(adapter):
    # 迅雷的按路径查找会把缺少编号的中间目录当成根目录。
    if getattr(adapter, "DRIVE_TYPE", "") == "xunlei":
        return "0"
    return getattr(type(adapter), "trash_listing_root", None)


def _live_lookup(adapter, paths, root):
    """从根开始。每次核验只在这次调用内共享同级目录，绝不复用路径缓存。"""
    from app.services.lsdir_engine.cliff_guard import extract_listing_items_strict

    segments = {p: p.strip("/").split("/") for p in paths}
    pending = {root: list(segments)} if paths else {}
    found = {}
    level = 0
    while pending:
        by_parent, pending = pending, {}
        for parent, children in by_parent.items():
            listing = adapter.ls_dir(parent, max_items=0)
            rows = extract_listing_items_strict("删除前核对目录", listing)
            if not accepted(listing) or int((listing.get("metadata") or {}).get("_total") or 0) > len(rows):
                raise ValueError("网盘目录不完整")
            matches = {}
            for row in rows:
                matches.setdefault(row.get("file_name"), []).append(row)
            for path in children:
                parts = segments[path]
                candidates = matches.get(parts[level], [])
                if not candidates:
                    continue
                if len(candidates) != 1:
                    raise ValueError("目录中有多个同名项目")
                row = candidates[0]
                fid = str(row.get("fid") or "").strip()
                guard_target(fid, root)
                if fid == parent or (adapter.DRIVE_TYPE in ("115", "123pan") and
                                     not (fid.isascii() and fid.isdigit() and not fid.startswith("0"))):
                    raise ValueError("网盘返回的文件编号无效")
                for key in ("parent_fid", "parentFileId", "ParentFileId", "pid", "parent_id", "pdir_fid", "cid"):
                    if row.get(key) is not None and str(row[key]).strip() != parent:
                        raise ValueError("文件所在目录已变化")
                folder = row.get("dir", row.get("is_dir"))
                if not isinstance(folder, bool) or row.get("type_unknown"):
                    raise ValueError("无法判断文件类型")
                if level + 1 < len(parts):
                    if not folder:
                        raise ValueError("路径中的文件夹已变化")
                    pending.setdefault(fid, []).append(path)
                else:
                    found[path] = (fid, dict(row, verified_parent_fid=parent))
        level += 1
    return found


def _path_based(adapter, fid):
    return (fid.startswith("/") or getattr(adapter, "dir_id_mode", "") == "path"
            or getattr(adapter, "DRIVE_TYPE", "") == "openlist")


def permanent_preview(account, adapter, targets, *, dry_run, token):
    """Bind the public /trash preview to this account and its exact path-based selection."""
    from app.core.settings import settings
    from app.services._parts_b7_fix1.manifest import digest

    paths = [t for t in targets if _path_based(adapter, t["fid"])]
    if not paths and not dry_run and token is None:
        return None
    # Only legacy internal calls without a path-mode contract may select uncached files by name.
    # The HTTP route always sends a string, including when the token is missing.
    if (not dry_run and token is None and getattr(adapter, "dir_id_mode", "") != "path"
            and not getattr(adapter, "requires_delete_identity", False)
            and all(t["is_dir"] is False and "expected_size" not in t and not t.get("object_identity")
                    for t in targets)):
        return None
    # A path is reusable. Bind a fresh observation on both preview and confirm,
    # including cache hits and direct path FIDs from the account browser.
    if paths:
        verify_targets(adapter, paths, permanent=True, bind_preview=True)
    selection = [(t["path"], t["fid"], t["is_dir"], t.get("expected_size"),
                  parse_remote_timestamp_ms(t.get("expected_modified"), naive_tz=timezone.utc),
                  t.get("object_identity")) for t in targets]
    payload = digest("permanent-trash-v2", account.id, account.drive_type, selection)
    signature = hmac.digest(settings.jwt_secret_key.encode(), payload.encode(), "sha256").hex()
    if not dry_run and (not token or not hmac.compare_digest(signature.encode(), token.encode())):
        raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "永久删除预览缺失或目标已变化，请重新预览")
    return signature


def _check_parent(item, expected):
    if expected not in (None, ""):
        for key in ("parent_fid", "parent_file_id"):
            if item.get(key) is not None and str(item[key]).strip() != str(expected):
                raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "文件所在目录已变化，请重新预览")


def lookup(adapter, paths, *, permanent=False):
    """Some drives (including 189) only resolve folders through get_fids."""
    from app.services.lsdir_engine.cliff_guard import extract_listing_items_strict

    root = _listing_root(adapter)
    if root is not None:
        try:
            return _live_lookup(adapter, paths, root)
        except Exception as exc:
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法核对网盘目录和文件，请刷新后重试") from exc
    found = _direct_lookup(adapter, paths)
    # A resolver returning just a path gives no type evidence. Confirm it
    # through a fresh parent listing when this adapter supports one.
    incomplete = {p for p, (fid, row) in found.items() if (permanent or _path_based(adapter, fid))
                  and not any(key in row for key in ("is_dir", "dir", "file_type"))}
    if getattr(adapter, "DRIVE_TYPE", "") == "openlist" and not incomplete:
        return found
    if not callable(getattr(adapter, "ls_dir", None)):
        return found
    pending = (set(paths) - found.keys()) | incomplete
    parents = _direct_lookup(adapter, [posixpath.dirname(p) for p in pending])
    for directory, (parent, _) in parents.items():
        if not directory or not parent:
            continue
        entries = extract_listing_items_strict("trash", adapter.ls_dir(parent))
        for row in entries:
            name = row.get("file_name") or row.get("name") or row.get("fileName") or row.get("server_filename")
            fid = str(row.get("fid") or row.get("file_id") or row.get("fs_id") or "").strip()
            if not name or posixpath.basename(name) != name or not fid:
                continue
            path = posixpath.join(directory, name)
            if path in pending:
                _check_parent(row, parent)
                if path in found and (path not in incomplete or found[path][0] != fid):
                    raise ValueError("ambiguous directory entry")
                incomplete.discard(path)
                found[path] = (fid, dict(row, verified_parent_fid=parent))
    return found


def current_path(adapter, fid):
    from app.services.drive_trash import _validate_trash_path
    reverse = getattr(adapter, "resolve_path_by_fid", None)
    value = reverse(fid) if callable(reverse) else None
    if not value and callable(getattr(adapter, "get_file_info", None)):
        info = adapter.get_file_info(fid)
        if isinstance(info, dict) and info.get("code") in (None, 0, "0"):
            data = info.get("data") or info
            if isinstance(data, dict) and str(data.get("fid") or data.get("fileId") or data.get("file_id") or "") == fid:
                value = data.get("full_path") or data.get("file_path") or data.get("path")
    if isinstance(value, str) and value.startswith("/"):
        return _validate_trash_path(value)
    return None


def remote_modified(item):
    return next((item[k] for k in ("modified", "updated_at", "mtime", "server_mtime") if item.get(k)), None)


def same_display_time(left, right):
    # File-manager listings expose UTC timestamps at second precision.
    a, b = (parse_remote_timestamp_ms(value, naive_tz=timezone.utc) for value in (left, right))
    return a > 0 and b > 0 and a // 1000 == b // 1000


_OBJECT_KEYS = ("id", "raw_id", "object_id", "source_fid", "sign_digest", "hash", "etag", "hash_info", "hashinfo")


def object_identity(item):
    identity = {key: item[key] for key in (*_OBJECT_KEYS, "size", "created")
                if item.get(key) not in (None, "", {})}
    if stamp := remote_modified(item):
        identity["modified"] = stamp
    if item.get("sign"):
        from app.extensions.adapters.openlist_adapter import openlist_sign_digest
        if digest := openlist_sign_digest(item):
            identity["sign_digest"] = digest
    return identity


_HASH_DIGEST_KEYS = frozenset({"sha1", "sha256", "md5", "crc32", "etag", "digest", "blake3", "quickxor", "gcid", "ed2k"})
_HEX_DIGEST_KEYS = frozenset({"sha1", "sha256", "md5", "crc32", "blake3", "gcid", "ed2k", "digest"})
_HASH_ALGO_NAMES = frozenset({"sha1", "sha256", "sha512", "md5", "crc32", "crc64", "blake3", "quickxor", "gcid", "ed2k", "etag"})


def _has_object_identity(identity, path):
    # Provider IDs and digests can identify an object. Timestamps only detect changes.
    def usable(value, *, is_digest=False, hex_only=False):
        if type(value) is int:
            return not is_digest and value > 0
        if not isinstance(value, str):
            return False
        text = value.strip().strip('"').strip()
        low = text.lower()
        if (low in {"", "null", "none", "0", "{}", "[]", "root", ".", ".."}
                or "/" in text or "\\" in text or text == path.lstrip("/")):
            return False
        if is_digest:
            compact = "".join(ch for ch in low if ch.isalnum())
            if not compact or compact in _HASH_ALGO_NAMES:
                return False
            if hex_only:
                return len(low) >= 8 and all(ch in "0123456789abcdef" for ch in low)
        return True

    for key in _OBJECT_KEYS:
        value = identity.get(key)
        if key in ("hash", "hash_info", "hashinfo"):
            if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
                try:
                    value = json.loads(value)
                except (ValueError, RecursionError):
                    value = None
            if isinstance(value, dict):
                pairs = tuple(
                    (k.strip().lower(), v) for k, v in value.items()
                    if isinstance(k, str) and k.strip().lower() in _HASH_DIGEST_KEYS
                )
                if any(isinstance(v, str) and usable(v, is_digest=True, hex_only=(dk in _HEX_DIGEST_KEYS)) for dk, v in pairs):
                    return True
            elif isinstance(value, str) and usable(value, is_digest=True):
                return True
        elif usable(value, is_digest=(key in ("sign_digest", "etag"))):
            return True
    return False


def _verify_object(target, item, *, strict, bind_preview=False):
    identity = object_identity(item)
    previous = target.get("object_identity") or {}
    mismatch = bool(previous) and previous != identity
    if target.get("expected_size") is not None and not target["is_dir"]:
        mismatch |= item.get("size") != target["expected_size"]
    modified = target.get("expected_modified")
    if strict and not _has_object_identity(identity, target["path"]):
        raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法确认同路径网盘对象的身份，已停止删除")
    if strict and not previous and not bind_preview and (
            not modified or (not target["is_dir"] and target.get("expected_size") is None)):
        raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "缺少原选网盘对象的身份信息，请刷新后重新选择")
    if modified:
        expected_ms = parse_remote_timestamp_ms(modified, naive_tz=timezone.utc)
        mismatch |= not expected_ms or expected_ms != parse_remote_timestamp_ms(remote_modified(item))
    if mismatch or item.get("name", posixpath.basename(target["path"])) != posixpath.basename(target["path"]):
        raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "网盘对象身份已变化，已停止删除")
    target["object_identity"] = identity


def verify_targets(adapter, targets, *, permanent=False, bind_preview=False):
    paths = [t["path"] for t in targets]
    for t in targets:
        guard_target(t["fid"])
        if not t["path"] or t["path"] == "/":
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法核对文件所在目录，已停止删除")
    try:
        found = lookup(adapter, paths, permanent=permanent)
    except (OSError, ValueError, RuntimeError) as exc:
        raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法确认网盘对象身份，已停止删除") from exc
    verify_observations(adapter, targets, found, permanent=permanent, bind_preview=bind_preview)


def verify_observations(adapter, targets, found, *, permanent=False, bind_preview=False):
    live_only = _listing_root(adapter) is not None
    for t in targets:
        fid, path = str(t["fid"]), t["path"]
        live, item = found.get(path, (None, {}))
        if live != fid and (live_only or live or current_path(adapter, fid) != path):
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "未能实时确认文件路径与标识，已阻止删除")
        path_based = _path_based(adapter, fid)
        for key in ("expected_parent_fid", "parent_fid", "verified_parent_fid"):
            _check_parent(item, t.get(key))
        _check_parent(item, item.get("verified_parent_fid"))
        kind = item.get("is_dir", item.get("dir"))
        if kind is None and str(item.get("file_type")) in ("0", "1"):
            kind = str(item["file_type"]) == "0"
        if (item.get("type_unknown") or ("dir" in item and item["dir"] != kind)
                or (kind is not None and (type(kind) is not bool or
                    (t.get("is_dir") is not None and t["is_dir"] != kind)))
                or ((live_only or path_based or permanent) and (live != fid or type(kind) is not bool))
                or ((path_based or permanent) and type(t.get("is_dir")) is not bool
                    and not (bind_preview and fid == path and t.get("is_dir") is None))):
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法确认文件类型或类型已变化，已停止删除")
        if kind is not None:
            t["is_dir"] = kind
        if path_based:
            _verify_object(t, item, strict=permanent or getattr(adapter, "requires_delete_identity", False) is True,
                           bind_preview=bind_preview)
            if bind_preview:
                t["size"] = item.get("size", t.get("size", 0))
        if live_only:
            t["verified_parent_fid"] = item["verified_parent_fid"]


def parent_batches(targets, options):
    groups = {}
    for item in targets:
        parent = item.get("verified_parent_fid")
        if parent in (None, ""):
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法确认删除目标的父目录")
        groups.setdefault(parent, []).append(item["fid"])
    return [(fids, dict(options, expected_parent_fid=parent)) for parent, fids in groups.items()]


def delete_verified(adapter, targets, *, permanent=False):
    """115 和迅雷按实时核验的父目录提交。天翼详情缺失或串号时不提交整批。"""
    drive = getattr(adapter, "DRIVE_TYPE", "")
    options = {"permanent": True} if permanent is True and drive in ("xunlei", "openlist") else {}
    if getattr(adapter, "requires_delete_identity", False) is True:
        if not all(item.get("object_identity") for item in targets):
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "未核对网盘对象身份，已停止删除")
        # The account fence may have waited since the first lookup. Recheck the entire batch.
        verify_targets(adapter, targets, permanent=True)
    if getattr(type(adapter), "bind_trash_parent", False) or (permanent is True and drive == "xunlei"):
        confirmed = []
        by_fid = {item["fid"]: item for item in targets}
        for fids, kwargs in parent_batches(targets, options):
            try:
                checked(adapter.delete(fids, **kwargs))
            except Exception as exc:
                if not confirmed:
                    raise
                raise PartialTrashError(f"分组删除部分成功：{scrub_sensitive_text(str(exc))}", confirmed) from exc
            confirmed.extend(by_fid[fid] for fid in fids)
        return {"code": 0, "deleted_fids": list(by_fid)}
    if drive == "cloud189" and callable(getattr(adapter, "_get_file_info", None)):
        for item in targets:
            info = adapter._get_file_info(item["fid"])
            if (not isinstance(info, dict) or str(info.get("fileId") or "") != item["fid"]
                    or info.get("fileName") != posixpath.basename(item["path"])
                    or str(info.get("isFolder")) not in (("1", "True") if item["is_dir"] else ("0", "False"))):
                raise ValueError("天翼云盘未能确认文件和所在目录，已停止删除")
    return adapter.delete([item["fid"] for item in targets], **options)


def check_storage_space(account, adapter=None):
    if account.drive_type != "cloud189":
        return
    from app.extensions.runtime.adapter_registry import AdapterRegistry
    config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    if (str(config.get("storage_space") or "").strip().lower() == "family"
            or getattr(adapter, "_storage_space", "") == "family"):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", "天翼家庭云暂不支持此回收站操作，已停止以免影响个人云")


def purge_batch(bind, account, adapter, rows, now):
    from app.services.drive_trash import SOFT_DELETE_ROOT, _validate_trash_path, get_soft_delete_keep_days
    get_soft_delete_keep_days(account)
    from app.services.delete_protection import validate_trash_targets_protected

    check_storage_space(account, adapter)
    verified, unresolved = [], []
    for row in rows:
        if not row.fid or row.drive_type != account.drive_type or not account.enabled:
            unresolved.append(row)
            continue
        from app.services.delete_protection import live_cache_fid
        handle = live_cache_fid(row.fid, row.dst_path, account.drive_type) if row.fid.startswith("olp:") else row.fid
        path = current_path(adapter, handle)
        if not path:
            matches = lookup(adapter, [row.dst_path, row.src_path])
            paths = [p for p, (fid, _) in matches.items() if fid == handle]
            if len(paths) == 1:
                path = _validate_trash_path(paths[0])
        if not path or path == "/" or path == SOFT_DELETE_ROOT:
            unresolved.append(row)
        elif not path.startswith(SOFT_DELETE_ROOT + "/"):
            row.restored_at = now
        elif path == row.dst_path and row.fid not in ("0", "root", "/"):
            verified.append((row, handle))
        else:
            unresolved.append(row)
    if verified:
        targets = [dict(fid=handle, path=r.dst_path, is_dir=r.is_dir) for r, handle in verified]
        from app.db.session import session_scope
        with session_scope(bind=bind, auto_commit=False) as read:
            validate_trash_targets_protected(read, account_id=account.id, targets=targets)
        verify_targets(adapter, targets, permanent=True)
        checked(delete_verified(adapter, targets))
        for r, _ in verified:
            r.purged_at = now
    return len(verified), len(unresolved)


def owned_mutation(fn=None, *, allow_native=False):
    """Isolate durable acknowledgements from unrelated caller edits."""
    if fn is None:
        return lambda target: owned_mutation(target, allow_native=allow_native)

    @wraps(fn)
    def run(db, **options):
        from app.db.session import isolated_short_session, sqlite_session_holds_write_lock
        if options.get("dry_run", True):
            return fn(db, **options)
        if sqlite_session_holds_write_lock(db):
            # Existing file-manager transactions may contain earlier native deletes.
            if allow_native and not db.info.get("retiring_operation"):
                return fn(db, **options)
            raise bad_request("DRIVE_TRASH_FAILED", "已有未提交的写事务，未执行删除")
        with isolated_short_session(db) as writer:
            writer.info["owned_delete"] = True
            op = db.info.get("retiring_operation")
            if op:
                writer.info["retiring_operation"] = op
            result = fn(writer, **options)
            writer.commit()
            if op and "retiring_operation" not in writer.info:
                db.info.pop("retiring_operation", None)
            return result
    return run
