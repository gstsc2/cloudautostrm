"""Only remove a generated STRM for its proven source. Never infer sidecar ownership."""
from contextlib import contextmanager
from pathlib import Path
import logging

from sqlalchemy import select

from app.core.path_utils import media_identity
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.models.strm_manifest_entry import StrmManifestEntry as Entry
from app.services.dl302_strm_parts import manifest_store, shared_write

logger = logging.getLogger(__name__)


def _proof(db, owners, account, root, path, fid):
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts.prune_safety import uncertain_replica

    entry = owners.project(account, path, fid=fid, deleting=True)
    if not entry or not entry.rel.lower().endswith(".strm"):
        return None
    target = shared_write.output_path(root, entry.rel)
    if not target or not target.is_file():
        return None
    row = db.scalar(select(Entry).where(
        Entry.root_key == manifest_store.compute_strm_root_key(root), Entry.mode == owners.mode,
        Entry.account_id == account.id, Entry.rel_path_hash == manifest_store.compute_rel_path_hash(entry.rel),
    ).execution_options(populate_existing=True))
    if not row or manifest_store.effective_manifest_rel_path(row) != entry.rel:
        return None
    identity = media_identity(target)
    if not identity["st_ino"] or identity["size"] > 16384:
        return None
    url = target.read_text(encoding="utf-8-sig").strip()
    if (row.url_hash != strm._hash_strm_url(url)
            or not strm.is_cloudautostrm_owned_strm_url(url, prefix_url=owners.config.get("strm_prefix_url"))
            or not shared_write.can_remove(db, root, owners.mode, entry,
                                           token=owners.config.get("dl2_url_token"), fid=fid)):
        return None
    if owners.shared and (owners.winner(entry.rel, excluded=(account.id, path, fid))
                          or uncertain_replica(owners, account.id, entry.rel)
                          or owners.winner(entry.rel, skip_account=account.id, protection_only=True)):
        return None
    return dict(account_id=account.id, path=path, fid=fid, root=str(root), mode=owners.mode,
                rel=entry.rel, id=row.id, url_hash=row.url_hash, identity=identity)


def _context(db, account):
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts.ownership import Ownership

    config = strm.load_effective_strm_config(db, create_if_missing=False)
    root = Path(config.get("strm_root_dir") or "")
    if (not config.get("strm_enabled") or not config.get("strm_prefix_url")
            or not root.is_absolute() or not root.is_dir() or root.is_symlink()):
        return None
    from app.core.net_safety import validate_strm_root_path
    validate_strm_root_path(str(root))
    return Ownership(db, config, account), root


def cloud_links(db, account_id, items, *, sources=None):
    from app.services.delete_protection import live_cache_fid, norm_cloud_path, snapshot_sources
    from app.services._parts_b7_fix1.manifest import MAX_PREVIEW_PROOF_ITEMS, ProofLimitExceeded

    if len(items) > MAX_PREVIEW_PROOF_ITEMS:
        raise ProofLimitExceeded()
    if sources is None:
        sources = snapshot_sources(db, account_id, items)
    if len(sources) > MAX_PREVIEW_PROOF_ITEMS:
        raise ProofLimitExceeded()
    account = db.get(DriveAccount, account_id)
    context = _context(db, account) if account and items else None
    if not context:
        return []
    owners, root = context
    sources = dict(sources)
    for item in items:
        path = norm_cloud_path(item.get("path"))
        if item.get("fid") and not item.get("is_dir"):
            fid = live_cache_fid(item["fid"], path, account.drive_type)
            if path in sources and (not sources[path] or sources[path][0] != fid):
                sources[path] = None
            else:
                sources[path] = (fid, "")
            if len(sources) > MAX_PREVIEW_PROOF_ITEMS:
                raise ProofLimitExceeded()
    links = {}
    for path, source in sorted(sources.items()):
        if not source:
            continue
        try:
            proof = _proof(db, owners, account, root, path, source[0])
            if proof:
                links[proof["rel"]] = proof if proof["rel"] not in links else None
        except (OSError, UnicodeError, ValueError) as exc:
            logger.warning("未能确认播放链接归属，已保留 %s: %s", path, exc)
    return [proof for proof in links.values() if proof]


@contextmanager
def capture_removed_strm_paths(db):
    """The cloud finalizer forwards counts only. Collect confirmed unlinks in its session."""
    paths = []
    db.info["removed_strm_rel_paths"] = paths
    try:
        yield paths
    finally:
        db.info.pop("removed_strm_rel_paths", None)


def apply_links(db, account, items, links):
    import posixpath
    from app.services import dl302_strm as strm

    removed, errors = [], []
    context = _context(db, account) if links else None
    for proof in links:
        path, fid, rel = proof["path"], proof["fid"], proof["rel"]
        if proof["account_id"] != account.id or not any(
                (it.get("is_dir") and path.startswith(it["path"].rstrip("/") + "/"))
                or (it["path"] == path and str(it["fid"]) == fid) for it in items):
            continue
        try:
            with strm.rebuild_journal.path_lock(rel):
                if not context:
                    raise ValueError("输出配置已变化")
                owners, root = context
                current = db.scalar(select(Cache.fid).where(Cache.account_id == account.id, Cache.full_path == path))
                if current or _proof(db, owners, account, root, path, fid) != proof:
                    raise ValueError("文件、索引或归属已变化")
                target = shared_write.output_path(root, rel)
                if not target or media_identity(target) != proof["identity"]:
                    raise ValueError("播放文件已变化")
                target.unlink()
                entry_row = db.get(Entry, proof["id"])
                if entry_row is not None:
                    db.delete(entry_row)
                removed.append(rel)
                if strm.is_full_strm_rebuild_active(root.as_posix()):
                    strm.record_strm_deleted_during_full_rebuild(rel, root_key=root.as_posix())
        except (ValueError, OSError, UnicodeError) as exc:
            errors.append(f"未清理播放链接 {rel}：{exc}")
    if "removed_strm_rel_paths" in db.info:
        db.info["removed_strm_rel_paths"].extend(removed)
    return dict(ok=not errors, applied=True, removed=len(removed), removed_sidecars=0,
                removed_dirs=sorted({posixpath.dirname(p) for p in removed if posixpath.dirname(p)}),
                removed_strm_rel_paths=removed, errors=errors, needs_full_rebuild=False)


def preview(links):
    return dict(strm_file_count=len(links), strm_files=[p["identity"]["path"] for p in links[:50]])


def preview_cloud(db, account_id, items, mode):
    from app.services.delete_protection import snapshot_sources
    from app.services._parts_b7_fix1 import manifest

    try:
        if len(items) > manifest.MAX_PREVIEW_PROOF_ITEMS:
            raise manifest.ProofLimitExceeded()
        sources = snapshot_sources(db, account_id, items)
        planned = cloud_links(db, account_id, items, sources=sources)
        token = manifest.cloud_digest(mode, account_id, items, planned, sources)
        return dict(preview(planned), truncated=False, preview_token=token)
    except manifest.ProofLimitExceeded:
        return dict(preview([]), truncated=True, preview_token="")
