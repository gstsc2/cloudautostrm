"""Version fences and short, independent playback lease transactions."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

from sqlalchemy import select, update

from app.db.session import session_scope
from app.models.media_replica import MediaReplica as Replica
from app.models.system_config import SystemConfig
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as File
from .content_equivalence import object_version
from . import policy_store


_RAPID_DIGEST = {"123pan": ("md5", 32), "cloud139": ("sha256", 64)}


def _upload_key(mid, sid, drive, source):
    # Shared by foreground writes and leased retries. Attempt numbers change on recovery.
    identity = [mid, sid, drive, source["source_fid"], source["source_version"]]
    return "jit:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:60]


def replica_digest(replica):
    kind, _ = _RAPID_DIGEST[replica.replica_drive_type]
    return getattr(replica, "content_" + kind)


def upload_digest(db, mid, sid, drive, source, size, *, pin="", hit=None):
    """Commit the exact upload hash before dispatch. A concurrent insert fails closed."""
    kind, length = _RAPID_DIGEST[drive]
    key = _upload_key(mid, sid, drive, source)
    stmt = select(SystemConfig).filter_by(config_key=key)
    row = db.scalar(stmt.with_for_update() if pin else stmt)
    saved = replica_digest(hit) if hit else None
    if row:
        data = json.loads(row.config_json)
        if data["kind"] != kind or data["size"] != size or (saved and saved != data["digest"]):
            raise RuntimeError("source_changed")
        saved = data["digest"]
    if (row or saved) and (not re.fullmatch(r"[0-9a-f]+", saved or "") or len(saved) != length
                           or (pin and pin != saved)):
        raise RuntimeError("source_changed")
    if pin and not row:
        db.add(SystemConfig(config_key=key, config_json=json.dumps(dict(kind=kind, digest=pin, size=size))))
    return saved or pin


def finish_upload(db, replica, source, digest):
    """Move the pending pin to the replica in the transaction that publishes it."""
    drive = replica.replica_drive_type
    kind, _ = _RAPID_DIGEST[drive]
    mid, sid = replica.origin_account_id, replica.replica_account_id
    key = _upload_key(mid, sid, drive, source)
    pending = db.scalar(select(SystemConfig).filter_by(config_key=key).with_for_update())
    if pending:
        if json.loads(pending.config_json) != dict(kind=kind, digest=digest, size=replica.file_size):
            raise RuntimeError("source_changed")
        db.delete(pending)
    if replica_digest(replica) not in (None, "", digest):
        raise RuntimeError("source_changed")
    setattr(replica, "content_" + kind, digest)


def topology(db):
    row = policy_store.latest(db)
    return policy_store.compiled(db, row) if row else None


def node_for(policy, aid):
    if policy and aid in policy.effective_accounts and policy.effective_accounts[aid].enabled:
        return next((a for a in policy.account_topology if a.account_id == aid), None)


def player_for(policy, mid, sid):
    node = node_for(policy, sid)
    source = node_for(policy, mid)
    return node if (node and source and source.role in ("storage", "storage_and_playback")
                    and node.role == "playback" and mid in node.sources
                    and node.drive_type == source.drive_type) else None


def identity(file):
    return dict(source_fid=file.fid, source_version=object_version(file) or f"{file.fid}:{file.size or 0}",
                content_hash=file.content_hash or "")


def source_file(db, aid, fid):
    return db.scalars(select(File).where(File.account_id == aid, File.fid == fid,
                      File.is_dir.is_(False)).limit(2)).one_or_none()


def matches(rep, size=0, **expected):
    digest = expected.pop("content_hash", None)
    if digest and (rep.content_hash or "").lower().removeprefix("sha256:") != digest.lower().removeprefix("sha256:"):
        return False
    return (not size or rep.file_size == size) and all(
        not value or getattr(rep, key) == value for key, value in expected.items())


def target_consistent(db, rep):
    # A materialized copy can predate the destination scan. A subsequent
    # scan with a conflicting size or digest always vetoes that copy.
    from .content_equivalence import _strong
    target = source_file(db, rep.replica_account_id, rep.replica_fid)
    if not target:
        return True
    digest, other = _strong(rep.content_hash), _strong(target.content_hash)
    return target.size == rep.file_size and not (digest and other and digest != other)


def ready_replicas(db, policy, master_id=None, target_id=None):
    stmt = select(Replica, File).join(File, (File.account_id == Replica.origin_account_id)
        & (File.fid == Replica.source_fid)).where(Replica.state == "active", Replica.replica_role == "sub_player",
        Replica.replica_fid != "", Replica.source_fid != "", File.is_dir.is_(False), File.size > 0)
    if master_id is not None:
        stmt = stmt.where(Replica.origin_account_id == master_id, Replica.replica_account_id == target_id)
    players = {(src, node.account_id): node.drive_type for node in policy.account_topology
               for src in node.sources if player_for(policy, src, node.account_id)}
    for rep, file in db.execute(stmt.execution_options(yield_per=500)):
        drive = players.get((rep.origin_account_id, rep.replica_account_id))
        if (drive and rep.origin_drive_type == rep.replica_drive_type == drive
                and matches(rep, file.size, **identity(file)) and target_consistent(db, rep)):
            yield rep


def retire(db, rep, *, release_deleted=False):
    # Release the unique live path without losing a draining generation or its pin.
    retired = hashlib.sha256(f"stale:{rep.id}:{rep.replica_fid}".encode()).hexdigest()
    return db.execute(update(Replica).where(Replica.id == rep.id, Replica.replica_fid == rep.replica_fid,
        Replica.state == rep.state, Replica.source_fid == rep.source_fid, Replica.source_version == rep.source_version,
        Replica.state.in_(("active", "orphaned", "stale", "deleted") if release_deleted else ("active", "orphaned")))
        .values(state="deleted" if rep.state == "deleted" else "stale", origin_path_hash=retired)).rowcount


def pin(bind, aid, fid, replica_id=0):
    if not aid or not fid:
        return -1 if replica_id else 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_scope(bind=bind) as db:
        where = (Replica.replica_account_id == aid, Replica.replica_fid == fid)
        rows = db.scalars(select(Replica).where(*where).order_by(Replica.id.desc())).all()
        if not rows:
            return -1 if replica_id else 0
        rep = next((r for r in rows if r.state == "active" and (not replica_id or r.id == replica_id)), None)
        if not rep:
            return -1
        if rep.source_fid:
            file = source_file(db, rep.origin_account_id, rep.source_fid)
            if not file or not matches(rep, file.size, **identity(file)) or not target_consistent(db, rep):
                retire(db, rep)
                return -1
        if rep.pinned_until and rep.pinned_until.replace(tzinfo=None) > now + timedelta(hours=5, minutes=59):
            return rep.id
        changed = db.execute(update(Replica).where(*where, Replica.id == rep.id, Replica.state == "active",
            Replica.source_version == rep.source_version).values(pinned_until=now + timedelta(hours=6)))
        return rep.id if changed.rowcount else -1
