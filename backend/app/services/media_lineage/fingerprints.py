"""L1 physical identities. A conflict is sticky until an explicit manual decision."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.cas_store import CasHashCache as Cas
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Entry
from app.models.media_lineage import MediaHashFingerprint as Fingerprint

MIN_SIZE = 10 * 1024 * 1024
_ALGORITHMS = {
    "115": "sha1", "aliyun": "sha1", "123pan": "md5", "cloud189": "md5",
    "guangya": "md5", "quark": "md5", "uc": "md5", "cloud139": "sha256",
    "xunlei": "xunlei_gcid",
}
_LENGTH = {"sha1": 40, "md5": 32, "sha256": 64, "xunlei_gcid": 40}


@dataclass(frozen=True, slots=True)
class HashKey:
    algo: str
    value: str
    size: int

    def __post_init__(self):
        if (self.size < MIN_SIZE or len(self.value) != _LENGTH.get(self.algo)
                or not re.fullmatch("[0-9a-f]+", self.value)):
            raise ValueError("invalid physical hash")

    @property
    def digest(self) -> str:
        return sha256(f"{self.algo}\x1f{self.value}\x1f{self.size}".encode()).hexdigest()


def hash_key(drive_type: str, content_hash: str, file_size: int, *, algo: str = "") -> HashKey | None:
    drive = drive_type.strip().lower()
    name = algo or _ALGORITHMS.get(drive)
    if drive not in _ALGORITHMS or not name or name not in _LENGTH or file_size < MIN_SIZE:
        return None
    if name == "xunlei_gcid" and drive != "xunlei":
        return None
    value = (content_hash or "").lower()
    if len(value) != _LENGTH[name] or not re.fullmatch("[0-9a-f]+", value):
        return None
    return HashKey(name, value, file_size)


def resolve_hash(db: Session, *, account_id: int, drive_type: str, fid: str,
                 file_size: int, content_hash: str = "") -> HashKey | None:
    drive = drive_type.strip().lower()
    if drive not in _ALGORITHMS or file_size < MIN_SIZE:
        return None
    direct = hash_key(drive, content_hash, file_size)
    if direct or not fid:
        return direct
    rows = db.execute(select(Entry.fid, Entry.content_hash, Entry.drive_type).where(
        Entry.account_id == account_id, Entry.fid == fid, Entry.is_dir.is_(False),
        (Entry.size == file_size) | Entry.size.is_(None),
    ).limit(2)).all()
    if len(rows) == 1 and rows[0].fid == fid and (rows[0].drive_type or drive).lower() == drive:
        if key := hash_key(drive, rows[0].content_hash, file_size):
            return key
    cached = db.scalars(select(Cas).where(
        Cas.account_id == account_id, Cas.file_id == fid, Cas.file_size == file_size,
    ).limit(2)).all()
    if len(cached) == 1 and cached[0].file_id == fid:
        for algo in ("sha256", "sha1", "md5"):
            if key := hash_key(drive, getattr(cached[0], algo), file_size, algo=algo):
                return key
    return None


def lookup_fingerprint(db: Session, key: HashKey | None) -> Fingerprint | None:
    if not key or key.size < MIN_SIZE:
        return None
    return db.scalar(select(Fingerprint).where(
        Fingerprint.fingerprint_hash == key.digest, Fingerprint.file_size == key.size,
        Fingerprint.hash_value == key.value, Fingerprint.hash_algo == key.algo,
        Fingerprint.status == "active", Fingerprint.conflict_count == 0,
    ).execution_options(populate_existing=True))


def _locked(db: Session, key: HashKey) -> Fingerprint | None:
    return db.scalar(select(Fingerprint).where(Fingerprint.fingerprint_hash == key.digest)
                     .with_for_update().execution_options(populate_existing=True))


def record_fingerprint(
    db: Session, key: HashKey | None, *, tmdb_id, media_type: str, trust_layer: str,
    season=None, episode=None, title=None, confidence=0.0, ai_fallback=False, source_lineage_id=None,
) -> Fingerprint | None:
    """Called inside the successful apply savepoint or the L6 correction transaction."""
    if not key or key.size < MIN_SIZE or media_type not in ("movie", "tv"):
        return None
    if not re.fullmatch(r"[0-9]{1,64}", str(tmdb_id)) or not int(tmdb_id):
        return None
    if trust_layer not in ("L6", "L2") and not (trust_layer == "L5" and confidence >= 0.9 and not ai_fallback):
        return None
    if media_type == "movie":
        season = episode = None
    tid = str(int(tmdb_id))
    row = _locked(db, key)
    if row is None:
        row = Fingerprint(fingerprint_hash=key.digest, hash_algo=key.algo, hash_value=key.value, file_size=key.size)
        db.add(row)
    elif trust_layer != "L6":
        if row.status != "active" or row.conflict_count:
            return row
        if (row.tmdb_id, row.media_type, row.season, row.episode) != (tid, media_type, season, episode):
            row.status = "conflict"
            row.conflict_count += 1
            db.flush()
            return row
        if row.trust_layer == "L6" or (row.trust_layer == "L2" and trust_layer == "L5"):
            return row
    row.tmdb_id, row.media_type, row.season, row.episode = tid, media_type, season, episode
    row.title = str(title or "")[:255] or None
    row.trust_layer, row.source_lineage_id = trust_layer, source_lineage_id
    row.status, row.conflict_count = "active", 0
    db.flush()
    return row


def revoke_fingerprint(db: Session, key: HashKey, old_tmdb_id) -> bool:
    row = _locked(db, key)
    if row is None or (old_tmdb_id and row.tmdb_id != str(old_tmdb_id)):
        return False
    row.status = "revoked"
    db.flush()
    return True
