"""Cross-drive evidence. A path locates the origin only. File IDs and object
versions bind both ends. A copy row alone cannot attest completion."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import re

from sqlalchemy import select

from app.core.playback_contract import DL2_DRIVE_TYPE_TO_KEY
from app.core.routing_v2_contracts import ContentEquivalence, is_auto_cross_drive_allowed
from app.models import DriveAccount, MediaReplica
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as File
from app.models.media_replica import compute_origin_path_hash
from app.models.routing_v2 import ContentEquivalenceLink as Link

_chain = ContextVar("routing_chain", default=((), ()))


@contextmanager
def visit_candidate(account_id, drive, max_hops=3):
    visited_accounts, visited_drives = _chain.get()
    if account_id in visited_accounts or drive in visited_drives or len(visited_accounts) >= min(3, max_hops):
        yield False
        return
    token = _chain.set((visited_accounts + (account_id,), visited_drives + (drive,)))
    try:
        yield True
    finally:
        _chain.reset(token)


def _strong(value):
    digest = str(value or "").lower().removeprefix("sha256:")
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else ""


def object_version(row):
    return row.updated_at_remote.isoformat() if row.updated_at_remote else ""


def register_equivalence(db, evidence):
    e = ContentEquivalence.model_validate(evidence)
    valid = (e.source_fid and e.target_fid and e.source_version and e.target_version
             and e.source_account_id != e.target_account_id)
    if not valid or not is_auto_cross_drive_allowed(e.tier):
        raise ValueError("insufficient evidence")
    if e.tier == "tier_a1" and not _strong(e.content_hash):
        raise ValueError("SHA-256 required")
    if e.tier == "tier_a2" and not (e.lineage_verified and e.completion_verified):
        raise ValueError("unverified copy")
    key = hashlib.sha256(e.model_dump_json().encode()).hexdigest()
    link = db.scalar(select(Link).where(Link.link_hash == key))
    if not link:
        link = Link(link_hash=key, **e.model_dump())
        db.add(link)
        db.flush()
    return link


def _targets(db, source):
    version = object_version(source)
    if not version or not source.size or source.size <= 0:
        return
    digest = _strong(source.content_hash)
    if digest:
        for target in db.scalars(select(File).where(
                File.content_hash == source.content_hash, File.size == source.size, File.is_dir.is_(False),
                File.account_id != source.account_id, File.updated_at_remote.is_not(None))):
            if _strong(target.content_hash) == digest:
                yield target
    for link in db.scalars(select(Link).where(Link.source_account_id == source.account_id,
            Link.source_fid == source.fid, Link.source_version == version, Link.file_size == source.size)):
        if not is_auto_cross_drive_allowed(link.tier):
            continue
        target = db.scalar(select(File).where(File.account_id == link.target_account_id,
            File.fid == link.target_fid, File.is_dir.is_(False), File.size == source.size))
        if not target or object_version(target) != link.target_version:
            continue
        other = _strong(target.content_hash)
        if digest and other and digest != other:
            continue
        if link.tier == "tier_a1" and digest and digest == other == _strong(link.content_hash):
            yield target
        if link.tier == "tier_a2" and link.lineage_verified and link.completion_verified:
            replica = db.scalar(select(MediaReplica).where(
                MediaReplica.origin_account_id == source.account_id, MediaReplica.replica_account_id == target.account_id,
                MediaReplica.origin_path_hash == compute_origin_path_hash(source.full_path),
                MediaReplica.source_fid == source.fid, MediaReplica.source_version == version,
                MediaReplica.replica_fid == target.fid, MediaReplica.file_size == source.size,
                MediaReplica.materialized_via.in_(("share_save", "rapid_upload", "peer_sub_share")),
                MediaReplica.state == "active"))
            if replica and not (_strong(replica.content_hash) and any(
                    h and h != _strong(replica.content_hash) for h in (digest, other))):
                yield target


def verified_peers(db, origin, meta):
    """Match live (account, FID, size) endpoints. Never cache a path-only proof."""
    info = meta.get(origin)
    if not info or not info[1] or info[2] or not info[3]:
        return set()
    source = db.scalar(select(File).where(File.account_id == origin, File.fid == info[1],
        File.size == info[3], File.full_path.in_(info[0]), File.is_dir.is_(False)))
    if not source:
        return set()
    from .policy_store import read_only_compiled
    from .ledger_service import _physical_ids
    aliases = _physical_ids(read_only_compiled(db), origin)
    return {row.account_id for row in _targets(db, source)
            if row.account_id not in aliases and (target := meta.get(row.account_id))
            and target[1] == row.fid and not target[2] and target[3] == row.size
            and row.full_path in target[0]}


def verified_candidates(db, drive_key, clean_path, source_ids=()):
    from app.services.dl302_settings import extract_dl302_cache_base_paths, extract_dl302_strm_scan_base_paths
    from .policy_store import latest, compiled

    accounts = {a.id: a for a in db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True)))}
    origins = []
    for aid, account in accounts.items():
        if source_ids and aid not in source_ids:
            continue
        if DL2_DRIVE_TYPE_TO_KEY.get(account.drive_type) != drive_key:
            continue
        paths = [base.rstrip("/") + "/" + clean_path.lstrip("/") for base in
                 extract_dl302_cache_base_paths(account) + extract_dl302_strm_scan_base_paths(account)]
        paths += [clean_path, "/" + clean_path.lstrip("/")]
        origins.extend(db.scalars(select(File).where(File.account_id == aid, File.full_path.in_(paths),
                                                     File.is_dir.is_(False))))
    if len(origins) != 1:
        return []
    row = latest(db)
    snapshot = compiled(db, row) if row else None
    seen = set()
    candidates = []
    for target in _targets(db, origins[0]):
        account = accounts.get(target.account_id)
        if not account or not target.fid or account.id in seen:
            continue
        dk = DL2_DRIVE_TYPE_TO_KEY.get(account.drive_type)
        if not dk or dk == drive_key:
            continue
        if snapshot:
            eff = snapshot.effective_accounts.get(account.id)
            if not eff or not eff.enabled or any(a.account_id == account.id and a.role in {"storage", "cas_backup"}
                                                 for a in snapshot.account_topology):
                continue
        seen.add(account.id)
        candidates.append((dk, account, target.full_path, target.fid, target.size))
    return candidates


def manifest_target_allowed(db, manifest, source_drive, target_drive, target_id, target_fid):
    if source_drive == target_drive:
        origin = next((src for src in manifest.get("sources", []) if isinstance(src, dict)
                       and DL2_DRIVE_TYPE_TO_KEY.get(src.get("drive_type"), src.get("drive") or src.get("drive_type"))
                       == source_drive), None)
        if not origin:
            return False
        aid = int(origin.get("account_id") or 0)
        fid = origin.get("fid") or origin.get("file_id")
        if (not aid or aid == target_id) and (not fid or str(fid) == str(target_fid)):
            return True
        source = db.scalar(select(File).where(File.account_id == aid, File.fid == fid, File.is_dir.is_(False)))
        from .ledger_service import _physical_ids
        from .policy_store import read_only_compiled
        if not source or target_id in _physical_ids(read_only_compiled(db), aid):
            return False
        return any(row.account_id == target_id and row.fid == target_fid
                                   for row in _targets(db, source))
    path = manifest.get("rel_path")
    if not path:
        return False
    return any(dk == target_drive and acc.id == target_id and fid == target_fid
               for dk, acc, _, fid, _ in verified_candidates(db, source_drive, path))
