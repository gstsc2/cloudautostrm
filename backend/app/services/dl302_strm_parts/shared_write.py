"""The file and its ownership checkpoint use one selected projection."""

import logging
import os
import stat
from pathlib import PurePosixPath

from sqlalchemy import select

from app.core.net_safety import is_path_within
from app.models.strm_manifest_entry import StrmManifestEntry as Entry
from app.services.dl302_strm_parts import manifest_store as store

logger = logging.getLogger(__name__)


def manifest_owner(db, root, mode, rel):
    return db.execute(select(Entry.account_id, Entry.url_hash).where(
        Entry.root_key == store.compute_strm_root_key(root), Entry.mode == mode,
        Entry.rel_path_hash == store.compute_rel_path_hash(rel),
    )).one_or_none()


def output_path(root, rel, *, trash_destination=False):
    if root.is_symlink() or getattr(root, "is_junction", lambda: False)() or "\\" in rel:
        return None
    path = root
    for i, component in enumerate(PurePosixPath(rel).parts):
        if component.casefold() == ".trash" and not (trash_destination and i == 0):
            return None
        if component in ("..", "/", ".") or (os.name == "nt" and ":" in component):
            return None
        path = path / component
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            return None
    return path if is_path_within(path.resolve(), root, strict_child=True) else None


def can_remove(db, root, mode, entry, *, token=None, fid=None):
    from app.services import dl302_strm as strm

    row = manifest_owner(db, root, mode, entry.rel)
    if row and row.account_id and row.account_id != entry.aid:
        return False
    target = output_path(root, entry.rel)
    if not target:
        return False
    if target.exists():
        from app.services.coordinate_broker import read_strm_anchor

        try:
            with target.open("rb") as src:
                raw = src.read(16385)
            url = raw.decode("utf-8-sig").strip()
        except (OSError, UnicodeError) as exc:
            logger.debug("Unreadable STRM ownership (%s)", type(exc).__name__)
            return False
        if len(raw) > 16384 or not url or url.split("?", 1)[0] != entry.url.split("?", 1)[0]:
            return False
        anchor = read_strm_anchor(target, strm_root=root, url_token=token)
        if anchor:
            if not anchor.verified or anchor.account_id != entry.aid or (fid and anchor.fid != str(fid)):
                return False
        elif row and (row.account_id != entry.aid or row.url_hash != strm._hash_strm_url(url)):
            return False
    return True if row and row.account_id else None


def directory_entry_matches(root, rel, digest, account_id, config):
    from app.services import dl302_strm as strm
    from app.services.coordinate_broker import read_strm_anchor

    target = output_path(root, rel)
    if not target:
        return False
    try:
        with target.open("rb") as stream:
            raw = stream.read(16385)
        url = raw.decode("utf-8-sig").strip()
    except (UnicodeError, OSError) as exc:
        logger.debug("Cannot verify STRM directory item (%s)", type(exc).__name__)
        return False
    if len(raw) > 16384 or not strm.is_cloudautostrm_owned_strm_url(url, prefix_url=config.get("strm_prefix_url")):
        return False
    if digest is not None and digest != strm._hash_strm_url(url):
        return False
    anchor = read_strm_anchor(target, strm_root=root, url_token=config.get("dl2_url_token"))
    return anchor is None or (anchor.verified and anchor.account_id == account_id)


def target_identity(path):
    from app.services.dl302_strm_parts.streaming_writer import _identity

    try:
        info = path.lstat()
    except FileNotFoundError:
        logger.debug("STRM 目标尚不存在，将在写入前复核")
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
        raise FileExistsError("Cannot verify existing STRM")
    return _identity(info)


def install(db, root, mode, winner, legacy, pending, switches, write, *, force, prefix_url="", old_path=None):
    from app.services import dl302_strm as strm

    rel, url, aid = winner.rel, winner.url, winner.aid
    target = output_path(root, rel)
    if not target or not url.strip():
        return "failed"
    previous = manifest_owner(db, root, mode, rel)
    old_hash = previous.url_hash if previous else legacy.get(rel)
    desired = strm._hash_strm_url(url)
    status = "unchanged"
    try:
        identity = target_identity(target)
        existing = None
        if identity is not None:
            with target.open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                return "conflict"
            existing = raw.decode("utf-8")
            if (old_hash != strm._hash_strm_url(existing)
                    and not strm.is_cloudautostrm_owned_strm_url(existing, prefix_url=prefix_url)):
                return "conflict"
    except (OSError, UnicodeError) as exc:
        logger.warning("无法核验 STRM 所有权，保留原文件 account=%s (%s)", aid, type(exc).__name__)
        return "conflict"
    try:
        if force or existing != url:
            write(target, url, stop_at=root, expected_identity=identity)
            status = "updated" if identity is not None else "added"
        if force and strm._read_managed_file(target) != url:
            return "failed"
    except FileExistsError:
        logger.warning("写入前 STRM 目标已变化，保留原文件 account=%s", aid)
        return "conflict"
    except (OSError, UnicodeError) as exc:
        logger.warning("STRM 原子写入或回读失败 account=%s (%s)", aid, type(exc).__name__)
        return "failed"
    if previous and previous.account_id and previous.account_id != aid:
        from app.services.storage_mutation_cache import record_switch
        record_switch(switches, previous.account_id, aid, winner.path, old_path)
        status = "updated"
    if status != "unchanged" or not previous or previous.account_id != aid or old_hash != desired:
        pending[rel] = (rel, desired, aid)
    if strm.is_full_strm_rebuild_active(root.as_posix()):
        strm.record_strm_added_during_full_rebuild(rel, root_key=root.as_posix(), url_hash=desired)
    return status
