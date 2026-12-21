"""A manual rematch is one transaction across aliases, cached results and file identity."""
from __future__ import annotations

from dataclasses import dataclass
import logging

from app.services.media_lineage import fingerprints as fp, store

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RevokeReport:
    aliases_changed: int = 0
    lineage_revoked: bool = False
    ambiguous: bool = False
    fingerprint_revoked: bool = False
    fingerprint_active: bool = False


def revoke_identity_cascade(
    db, *, account_id=None, fid="", strm_rel_path="", file_name="", parent_dir="",
    old_tmdb_id=None, new_tmdb_id=None, new_media_type=None, new_title=None, new_year=None,
    new_season=None, new_episode=None, old_title=None,
) -> RevokeReport:
    from app.services.monitor_organize.learned_aliases import _reconcile_aliases

    report = RevokeReport()
    with store.savepoint(db):
        row, report.ambiguous = store.find_for_revoke(db, account_id=account_id, fid=fid, strm_rel_path=strm_rel_path)
        report.aliases_changed = _reconcile_aliases(
            db, file_name=file_name, parent_dir=parent_dir, old_tmdb_id=old_tmdb_id or (row and row.tmdb_id),
            old_title=old_title, new_tmdb_id=new_tmdb_id, new_media_type=new_media_type,
            new_title=new_title, new_year=new_year, tombstone=row is not None,
        )
        if row is None:
            if report.ambiguous:
                logger.warning("Manual rematch: ambiguous lineage, skipped file identity correction")
            return report
        store.revoke_lineage(db, row)
        report.lineage_revoked = True
        key = fp.hash_key(row.drive_type, row.content_hash, row.file_size, algo=row.content_hash_algo)
        if not key and row.fid:
            # CAS hashing may have completed after ingestion.
            key = fp.resolve_hash(db, account_id=row.account_id, drive_type=row.drive_type,
                                  fid=row.fid, file_size=row.file_size)
            if key:
                row.content_hash_algo, row.content_hash = key.algo, key.value
        if not key:
            return report
        report.fingerprint_revoked = fp.revoke_fingerprint(db, key, old_tmdb_id or row.tmdb_id)
        # One unique row per physical hash. Flush revocation before restoring the new binding.
        active = fp.record_fingerprint(
            db, key, tmdb_id=new_tmdb_id, media_type=new_media_type, title=new_title,
            season=row.season if new_season is None else new_season,
            episode=row.episode if new_episode is None else new_episode,
            trust_layer="L6", source_lineage_id=row.id,
        )
        report.fingerprint_active = active is not None
    return report
