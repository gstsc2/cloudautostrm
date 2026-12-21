"""同步的清理边界。任务发现不创建删除动作，也不把快照路径当作云盘文件标识。"""

from contextlib import contextmanager, ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import posixpath
import re

from app.core.errors import bad_request
from app.core.net_safety import is_path_within
from app.core.path_utils import matches_media_identity, verify_published_media
from app.db.config_store import read_config_raw
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.delete_protection import assert_no_protected_delete_conflicts
from app.services.drive_account_roles import ensure_account_allows_ingest
from app.services.media_parser.types import is_video_filename
from app.services.openlist_mount_mappings import MAPPINGS_KEY, load_mounts, resolve_mount, strict_path, within
from app.services.trash_verification import _has_object_identity, object_identity


def file_path(root, rel):
    """先按原始段检查，再拼接。不得把越界路径折叠成另一个合法目标。"""
    base = strict_path(root)
    if not base or not isinstance(rel, str) or not strict_path("/" + rel) or rel.endswith("/"):
        raise RuntimeError("OpenList 同步文件超出授权目录或路径无效")
    return base + "/" + rel


def check_scan(endpoint, entries, strategy, *, two_way=False):
    if not (two_way or strategy.one_way_delete_extras or strategy.delete_source_after_sync):
        return
    files = [(path, m.size) for path, m in entries.items() if not m.is_dir]
    if ((endpoint.type == "openlist" and not strict_path(endpoint.path))
            or (not files and not (two_way or strategy.delete_source_after_sync))
            or (files and not any(size > 0 for _, size in files))
            or any(size < 0 or (size == 0 and is_video_filename(path, include_cas=True)) for path, size in files)):
        raise RuntimeError("扫描未确认有效文件或同步范围过宽，已停止清理并保留原快照")


def same_netdisk_account(source, target) -> bool:
    account_id = getattr(source, "account_id", None)
    if account_id and account_id == getattr(target, "account_id", None):
        return True

    def resolved_key(endpoint):
        name = (getattr(endpoint, "account_name", None) or "").strip()
        drive = (getattr(endpoint, "drive_type", None) or "").strip()
        return normalize_account_key(name, drive_type=drive) if name and drive else None

    key = resolved_key(source)
    return key is not None and key == resolved_key(target)


def netdisk_paths_overlap(source_path: str, target_path: str) -> bool:
    # 固定从网盘根目录解析，按完整目录名比较，避免把 /a 和 /ab 当成上下级。
    left, right = (
        posixpath.normpath("/" + path.strip().replace("\\", "/").lstrip("/")).casefold()
        for path in (source_path, target_path)
    )
    return posixpath.commonpath((left, right)) in (left, right)


def check_netdisk_roots(source, target) -> None:
    if source.type != "netdisk" or target.type != "netdisk" or not same_netdisk_account(source, target):
        return
    if netdisk_paths_overlap(source.path, target.path):
        raise bad_request("SYNC_ENDPOINT_COMBO_INVALID", "同一网盘账号下，源目录与目标目录不能相同或互相包含，以免反复复制文件")


def check_roots(source, target, local_root: Path):
    """即使当前没有删除动作，嵌套目录也可能在下次同步时覆盖唯一副本。"""
    check_netdisk_roots(source, target)
    if source.type == target.type == "local":
        left, right = ((local_root / ep.path.strip().replace("\\", "/").lstrip("/")).resolve()
                       for ep in (source, target))
        if (is_path_within(left, right) or is_path_within(right, left)
                or left.is_relative_to(right) or right.is_relative_to(left)):
            raise RuntimeError("本地源目录和目标目录不能相同或互相包含，请选择两个独立目录")
    if source.type == target.type == "openlist":
        left, right = (posixpath.normpath("/" + ep.path.lstrip("/")).rstrip("/") for ep in (source, target))
        if not left or not right or within(left, right) or within(right, left):
            raise RuntimeError("OpenList 源目录和目标目录不能相同或互相包含")


def check_actions(source, target, actions, source_map):
    """空子目录不能作为删除其下所有副本的证据。"""
    if not any(a["kind"] == "delete" for a in actions):
        return
    if source.type == target.type == "openlist":
        with SessionLocal() as db:
            mounts = load_mounts(db)
            src, dst = resolve_mount(mounts, source.path), resolve_mount(mounts, target.path)
            if not src or not dst:
                raise RuntimeError("无法核实 OpenList 镜像两端的挂载目录，暂停删除")
            left, right = src[1], dst[1]
            if src[0] == dst[0] and (within(left, right) or within(right, left)):
                raise RuntimeError("两个挂载的实际网盘目录重叠，暂停镜像删除")
    parents = set()
    for path, item in source_map.items():
        if not item.is_dir and item.size > 0:
            while path and path != "/":
                path = posixpath.dirname(path)
                parents.add(path)
    for action in actions:
        if action["kind"] == "delete":
            parent = posixpath.dirname(action["dst_rel"])
            if parent not in parents:
                raise RuntimeError("源子目录为空或已失联，暂停镜像删除")


def _mapped(db, mounts, path):
    mapped = resolve_mount(mounts, path)
    if not mapped:
        raise RuntimeError("无法确定 OpenList 文件所属网盘，已阻止自动清理")
    aid, cloud = mapped
    if any(aid == m.account_id and within(m.root, cloud) for m in mounts):
        raise RuntimeError("禁止删除挂载根目录")
    account = db.get(DriveAccount, aid)
    if not account or not account.enabled:
        raise RuntimeError("挂载账号不可用")
    ensure_account_allows_ingest(db, account=account, scene="同步清理")
    assert_no_protected_delete_conflicts(db, account_id=aid, paths=[cloud])
    return mapped


def _remote_file(client, path, size=None):
    response = client.fs_get(path)
    data = response.get("data") if isinstance(response, dict) and str(response.get("code")) == "200" else None
    if (not isinstance(data, dict) or data.get("is_dir") is not False or data.get("path", path) != path
            or data.get("name") != posixpath.basename(path) or type(data.get("size")) is not int
            or data["size"] <= 0 or (size is not None and data["size"] != size)):
        raise RuntimeError("无法复核 OpenList 文件，已停止清理")
    return data


def _sha256(item):
    """OpenList drivers may return a digest directly or in a JSON hash map."""
    values = []
    for key in ("sha256", "hash", "hashinfo", "hash_info"):
        value = item.get(key)
        if isinstance(value, str) and value.lstrip().startswith("{"):
            value = json.loads(value)
        if isinstance(value, dict):
            values.extend(v for k, v in value.items() if k.lower().replace("-", "") == "sha256")
        elif (key == "sha256" and value) or (isinstance(value, str) and len(value) == 64):
            values.append(value)
    if not values:
        return None
    digest = str(values[0]).lower()
    if not re.fullmatch("[0-9a-f]{64}", digest) or any(str(v).lower() != digest for v in values):
        raise RuntimeError("OpenList 文件校验值无效，已保留源文件")
    return digest


def _identity(path, item):
    # Never keep a raw signing token or download URL. Freeze nested hash maps too.
    identity = object_identity(dict(item, fid=path))
    for key in ("version", "version_id"):
        if item.get(key):
            identity[key] = item[key]
    digest = _sha256(item)
    if digest:
        identity["sha256"] = digest
    # A path signature or timestamp alone need not change on replacement.
    proof = {k: v for k, v in identity.items() if k != "sign_digest"}
    if not digest and not _has_object_identity(proof, path):
        return None
    return deepcopy(dict(identity, path=path))


def remote_identity(client, path, size):
    return _identity(path, _remote_file(client, path, size))


def verify_remote_identity(client, path, size, saved):
    if not saved or remote_identity(client, path, size) != saved:
        raise RuntimeError("OpenList 文件已变化或无法确认身份，已保留源文件")


def upload_receipt(path, size, data):
    """A successful PUT may acknowledge only a task, without identifying any file."""
    if not isinstance(data, dict) or data.get("is_dir") is not False:
        return None
    if (data.get("name") != posixpath.basename(path) or data.get("path", path) != path
            or type(data.get("size")) is not int or data["size"] != size):
        raise RuntimeError("OpenList 上传回执与目标不符，已保留源文件")
    return _identity(path, data)


def confirm_upload(current, sha256, receipt):
    """A lookup alone cannot identify the bytes accepted by PUT."""
    if not current:
        if receipt:
            raise RuntimeError("无法核对 OpenList 上传回执，已保留源文件")
        return None
    if current.get("sha256") and current["sha256"] != sha256:
        raise RuntimeError("OpenList 目标内容不一致，已保留源文件")
    if receipt:
        # Promotion changes the path and may also change its download signature.
        ignore = {"path", "sign_digest"} if current["path"] != receipt["path"] else set()
        if any(current.get(k) != v for k, v in receipt.items() if k not in ignore):
            raise RuntimeError("OpenList 目标与上传回执不一致，已保留源文件")
    return current if receipt or current.get("sha256") else None


def check_openlist_removal(client, directory, names, *, other=None, size=None, local_source=False, copy_from=None):
    """仅核验已由同步策略授权的文件。受管播放副本交由原生回收链处理。"""

    if any(not name or "/" in name or "\\" in name for name in names):
        raise RuntimeError("清理文件名无效")
    paths = [file_path(directory, name) for name in names]
    if not paths:
        raise RuntimeError("清理路径无效")
    if size is None:
        for path in paths:
            _remote_file(client, path)
    _authorize_removal(paths, other, local_source, copy_from)
    if size is not None:
        if len(paths) != 1:
            raise RuntimeError("请逐一核对要清理的源文件")
        return remote_identity(client, paths[0], size)


def _authorize_removal(paths, other, local_source, copy_from):
    from app.services.storage_mutation_target import requires_strm

    with SessionLocal() as db:
        mounts = load_mounts(db)
        if (local_source and other is None and copy_from is None and not mounts
                and read_config_raw(db, MAPPINGS_KEY, strict=True) in (None, [])):
            # 单向本地上传没有原生账号归属。只准替换已复核的目标文件，绝不用于删源。
            for path in paths:
                _, _, tail = path[1:].partition("/")
                assert_no_protected_delete_conflicts(db, paths=[path, "/" + tail])
            if requires_strm(db, None, paths, openlist=True):
                raise RuntimeError("无法排除播放链接托管，请配置挂载映射")
            return
        by_account = {}
        for path in paths:
            peer = file_path(copy_from, posixpath.basename(path)) if copy_from is not None else other
            counterpart = _mapped(db, mounts, peer) if peer is not None else None
            aid, cloud = _mapped(db, mounts, path)
            if counterpart and aid == counterpart[0] and cloud.casefold() == counterpart[1].casefold():
                raise RuntimeError("两个挂载指向同一文件，已保留源文件")
            by_account.setdefault(aid, []).append(cloud)
        for aid, cloud_paths in by_account.items():
            if requires_strm(db, aid, cloud_paths, openlist=True):
                raise RuntimeError("文件参与播放链接管理，请通过原生网盘核验副本后回收")


def copy_checked(client, src_dir, dst_dir, names, *, overwrite):
    if overwrite:
        check_openlist_removal(client, dst_dir, names, copy_from=src_dir)
    reply = client.fs_copy(src_dir, dst_dir, names, overwrite=overwrite, skip_existing=not overwrite, merge=False)
    if not isinstance(reply, dict) or str(reply.get("code")) != "200":
        raise RuntimeError("OpenList 未确认复制结果")
    return reply


def _mapped_native_leases(remote_paths) -> dict[str, list[str]]:
    """Coordinate OpenList leases with any mapped native drive accounts to exclude concurrent native writers."""
    extra: dict[str, list[str]] = {}
    if not remote_paths:
        return extra
    with SessionLocal() as db:
        mounts = load_mounts(db)
        if not mounts:
            return extra
        accounts: dict[int, str] = {}
        for raw in remote_paths:
            path = str(raw or "").strip()
            if not path:
                continue
            resolved = resolve_mount(mounts, path)
            if not resolved:
                continue
            aid, cloud_path = resolved
            if aid not in accounts:
                acc = db.get(DriveAccount, aid)
                accounts[aid] = str(acc.name or "").strip() if acc else ""
            acc_name = accounts[aid]
            if acc_name:
                extra.setdefault(normalize_account_key(acc_name), []).append(cloud_path)
    return extra


@contextmanager
def sync_writes(*, local=(), remote=()):
    # One atomic lease per account (including mapped native accounts), in canonical order for both directions.
    remote_list = [str(p) for p in remote if str(p or "").strip()]
    groups: dict[str, list[str]] = {
        normalize_account_key(None, is_local=True): [str(p) for p in local if str(p or "").strip()],
        normalize_account_key("openlist"): remote_list,
    }
    for key, mapped_paths in _mapped_native_leases(remote_list).items():
        groups.setdefault(key, []).extend(mapped_paths)
    with ExitStack() as stack:
        for key, paths in sorted(groups.items()):
            if paths:
                stack.enter_context(acquire_account_write(
                    key, paths=sorted(set(paths)), owner="sync_task", wait_seconds=120.0))
        yield


def remove_checked(client, directory, names, *, published=None, source_identity=None, size=None, **kwargs):
    live = check_openlist_removal(client, directory, names, size=size, **kwargs)
    if size is not None and (not source_identity or live != source_identity):
        raise RuntimeError("OpenList 源文件已变化或无法确认身份，已保留源文件")
    if published is not None:
        verify_published_media(published, require_digest=True)
        if size is not None:
            verify_remote_identity(client, file_path(directory, names[0]), size, source_identity)
            verify_published_media({k: v for k, v in published.items() if k != "sha256"}, require_digest=False)
    reply = client.fs_remove(directory, names)
    if not isinstance(reply, dict) or str(reply.get("code")) != "200":
        raise RuntimeError("OpenList 未确认清理结果")


def target_absent(client, path):
    from .sync_openlist_target_guard import _missing
    from app.thirdparty.openlist_client import OpenListError

    try:
        reply = client.fs_get(path)
    except OpenListError as exc:
        if _missing(exc):
            return True
        raise RuntimeError("无法确认目标是否存在，已保留源文件") from exc
    if isinstance(reply, dict) and str(reply.get("code")) == "404":
        return True
    if isinstance(reply, dict) and str(reply.get("code")) == "200" and isinstance(reply.get("data"), dict):
        return False
    raise RuntimeError("无法确认目标是否存在，已保留源文件")


def require_exclusive_rename(client):
    # fs_rename(overwrite=False) is only a hint. Require a separate provider
    # operation whose contract is atomic failure if the name is already taken.
    if not callable(getattr(type(client), "fs_rename_no_replace", None)):
        raise RuntimeError("OpenList 无法保证改名时不覆盖已有文件，已停止上传并保留源文件")


def finish_overwrite(client, temporary, name, expected_size, *, other=None, overwrite=True,
                     sha256=None, receipt=None):
    """确认暂存文件完整后才允许发布。回执不明时保留暂存副本供核对。"""
    reply = client.fs_get(temporary)
    item = reply.get("data") if isinstance(reply, dict) and str(reply.get("code")) == "200" else None
    if (not isinstance(item, dict) or item.get("name") != posixpath.basename(temporary)
            or item.get("path", temporary) != temporary
            or item.get("is_dir") is not False or type(item.get("size")) is not int
            or (overwrite and expected_size <= 0) or item["size"] != expected_size):
        raise RuntimeError("OpenList 暂存文件未完整落盘，已保留原文件")
    directory = posixpath.dirname(temporary)
    if sha256:
        receipt = confirm_upload(_identity(temporary, item), sha256, receipt)
    if overwrite:
        remove_checked(client, directory, [name], other=other, local_source=other is None)
        reply = client.fs_rename(temporary, name, overwrite=False)
    else:
        require_exclusive_rename(client)
        reply = client.fs_rename_no_replace(temporary, name)
    if not isinstance(reply, dict) or str(reply.get("code")) != "200":
        raise RuntimeError("OpenList 未确认暂存文件改名，请核对")
    return receipt


def verify_staged_size(stream, expected_size: int) -> None:
    """必须在 media_output 发布临时文件前复核，包含预期为零的文件。"""
    stream.flush()
    if os.fstat(stream.fileno()).st_size != expected_size:
        raise RuntimeError("暂存文件大小与预期不一致，已停止替换并保留原文件")


def check_local_removal(path, *, source_identity=None, retiring=False):
    with SessionLocal() as db:
        assert_no_protected_delete_conflicts(db, storage_kind="local", paths=[str(path)])
    if retiring and not matches_media_identity(path, source_identity):
        raise RuntimeError("传输期间源文件已变化，已保留源文件")
