"""Read committed remote evidence, target state and the actual managed STRM."""

import os
import posixpath
import stat
from pathlib import Path

from sqlalchemy import select

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.models.media_lineage import MediaIngestLineage as Lineage
from app.models.sync_file_snapshot import SyncFileSnapshot as Snapshot
from app.models.sync_task import SyncTask
from app.services import dl302_strm as strm
from app.services.storage_identity import valid_file_id
from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid
from app.services.media_lineage.store import lineage_key_hash
from app.services.dl302_strm_parts.incremental_ops import IncrementalStrmOp, apply_incremental_strm_ops
from app.services.dl302_strm_parts.ownership import Ownership
from app.services.dl302_strm_parts.shared_write import manifest_owner, output_path


class Blocked(Exception):
    """Only stable, non-sensitive reason codes belong in the retry ledger."""


def cached(db, aid, path):
    row = db.scalar(select(Cache).where(Cache.account_id == aid, Cache.full_path == path)
                    .execution_options(populate_existing=True))
    if row and (row.full_path != path or row.is_dir):
        raise Blocked("ambiguous_cache_path")
    return row


def verify(db, row, created, removed):
    account = db.get(DriveAccount, row.target_account_id)
    if not account or not account.enabled:
        raise Blocked("target_disabled")
    source = cached(db, row.account_id, removed["path"])
    if source:
        version = source.updated_at_remote.isoformat() if source.updated_at_remote else ""
        if (source.fid != removed["fid"] or (removed.get("size") and source.size and removed["size"] != source.size)
                or (removed.get("source_version") and version != removed["source_version"])):
            raise Blocked("source_changed")
    path, fid, size = created["path"], created.get("fid", ""), created.get("size")
    hit = cached(db, account.id, path)
    if (size is not None and size <= 0) or (hit and hit.size is not None and hit.size <= 0):
        raise Blocked("zero_size")
    if fid not in ("", None) and not valid_file_id(fid, account.drive_type, path):
        raise Blocked("invalid_target_fid")
    fid = str(fid or "")
    compact = compact_lsdir_cache_fid(fid, account.drive_type)
    if hit and not valid_file_id(hit.fid, account.drive_type, path):
        # Path-addressed adapters compact long IDs. A digest alone is never proof.
        if not fid or compact == fid or hit.fid != compact:
            raise Blocked("invalid_cached_fid")
    if not fid and not (hit and hit.size and hit.size > 0):
        raise Blocked("target_not_visible")
    if hit and ((fid and hit.fid not in (fid, compact)) or (size and hit.size and size != hit.size)):
        raise Blocked("target_changed")
    fid = fid or (hit.fid if hit else "")
    size = size or (hit.size if hit else 0)
    if row.account_id == account.id and (removed["path"] == path or (fid and fid == removed.get("fid"))):
        raise Blocked("same_identity")
    if task_id := created.get("sync_task_id"):
        task = db.execute(select(SyncTask.target_path, SyncTask.target_account_id, SyncTask.source_account_id)
                          .where(SyncTask.id == task_id)).one_or_none()
        if not task or task.target_account_id != account.id or task.source_account_id != row.account_id:
            raise Blocked("task_changed")
        rel = posixpath.relpath(path, "/" + task.target_path.strip("/"))
        if rel in (".", "..") or rel.startswith("../"):
            raise Blocked("target_outside_task")
        committed = db.scalar(select(Snapshot.size).where(Snapshot.sync_task_id == task_id,
            Snapshot.side == "target", Snapshot.rel_path == rel, Snapshot.is_dir.is_(False)))
    else:
        evidence = db.get(Lineage, created.get("lineage_id")) if created.get("lineage_id") else None
        if not (evidence and evidence.status == "active" and evidence.account_id == account.id
                and (evidence.target_path or evidence.origin_path) == path and evidence.fid == (fid if len(fid) <= 128 else "")
                and evidence.drive_type.strip().lower() == account.drive_type.strip().lower()
                and evidence.lineage_key_hash == lineage_key_hash(account.id, account.drive_type, fid, path)):
            raise Blocked("lineage_missing")
        committed = evidence.file_size
    if not committed or committed <= 0 or (size and size != committed):
        raise Blocked("target_state_missing")
    return account, IncrementalStrmOp("upsert", path, fid=fid, file_size=committed,
        pick_code=hit.pick_code if hit else "", retiring=(row.account_id, removed["path"], removed["fid"]))


def strm_configured(config):
    return bool(config.get("strm_enabled") and str(config.get("strm_prefix_url") or "").strip()
                and str(config.get("strm_root_dir") or "").strip())


def requires_strm(db, account_id, paths, *, openlist=False):
    config = strm.load_effective_strm_config(db, create_if_missing=False)
    if openlist and config.get("strm_enabled"):
        from app.services.dl302_settings import get_dl302_setting_readonly, parse_dl302_config_kv

        # 默认常开和 /strm 是运行时兜底，不能将未配置误判成显式启用，也不能掩盖缺失的根。
        row = get_dl302_setting_readonly(db)
        raw = parse_dl302_config_kv(getattr(row, "config_kv", ""))
        explicit = any(value.strip().casefold() in {"true", "1", "on", "yes"}
                       for value in (raw.get("StrmEnabled", ""), os.getenv("STRM_ENABLED", "")))
        if explicit and not raw.get("StrmRootDir"):
            return True
        if not strm_configured(config):
            return explicit or bool(raw.get("StrmRootDir") or raw.get("StrmPrefixURL")
                                    or config.get("strm_root_dir") != "/strm")
        if account_id is None:
            return True
    if not strm_configured(config):
        return False
    account = db.get(DriveAccount, account_id)
    owners = Ownership(db, config, account)
    for path in paths:
        if owners.project(account, path, deleting=True):
            return True
        if openlist:
            for source in owners.sources.get(account_id, ()):
                base = source.scan_base_path.rstrip("/")
                if base and not path.startswith(base + "/") and path.casefold().startswith(base.casefold() + "/"):
                    suffix = path.split("/", base.count("/") + 1)[-1]
                    if owners.project(account, base + "/" + suffix, deleting=True):
                        return True
    return False


def sync_and_check(db, account, op, *, write):
    config = strm.load_effective_strm_config(db, create_if_missing=False)
    if not strm_configured(config):
        return "not_applicable"
    owners = Ownership(db, config, account)
    incoming = owners.project(account, op.full_path, fid=op.fid, pick_code=op.pick_code, file_size=op.file_size)
    if not incoming:
        if owners.project(account, op.full_path, deleting=True):
            raise Blocked("strm_media_unavailable")
        return "not_applicable"
    projection = owners.winner(incoming.rel, incoming, excluded=op.retiring)
    if not projection or (op.retiring and projection.aid == op.retiring[0]):
        raise Blocked("target_not_owner")
    if write:
        result = apply_incremental_strm_ops(db, account=account, ops=[op], allow_delete=False, trigger="storage_envelope")
        if not result.get("ok") or not result.get("applied") or result.get("needs_full_rebuild"):
            raise Blocked("strm_write_failed")
    root = Path(config["strm_root_dir"]).resolve()
    target = output_path(root, projection.rel)
    if not target or not target.is_file() or not projection.url.strip() or strm._read_managed_file(target) != projection.url:
        raise Blocked("strm_unreadable")
    if os.name != "nt" and stat.S_IMODE(target.stat().st_mode) != 0o644:
        raise Blocked("strm_permissions")
    manifest = manifest_owner(db, root, owners.mode, projection.rel)
    if not manifest or manifest.account_id != projection.aid or manifest.url_hash != strm._hash_strm_url(projection.url):
        raise Blocked("manifest_owner_mismatch")
