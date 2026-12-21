"""Lossless paths and quarantine for unrepairable pre-overflow rows."""

import hashlib
import logging

from sqlalchemy import func, select

from app.models.strm_manifest_entry import StrmManifestEntry as Entry

logger = logging.getLogger(__name__)


def effective_manifest_rel_path(entry):
    """Use the same expression for SQL projections and materialized entries."""
    if entry is Entry:
        return func.coalesce(func.nullif(entry.rel_path_overflow, ""), entry.rel_path)
    return entry.rel_path_overflow or entry.rel_path


def legacy_truncated(entry) -> bool:
    return (
        entry.rel_path_overflow is None and len(entry.rel_path) == 750
        and hashlib.sha256(entry.rel_path.encode("utf-8")).hexdigest() != entry.rel_path_hash
    )


def legacy_prefixes(db, root, mode):
    """Protect both the ambiguous prefix itself and the unseen suffix on disk."""
    from app.services.dl302_strm_parts.manifest_store import compute_strm_root_key

    rows = db.execute(select(Entry.rel_path, Entry.rel_path_hash, Entry.rel_path_overflow).where(
        Entry.root_key == compute_strm_root_key(root), Entry.mode == mode,
        Entry.rel_path_overflow.is_(None), func.char_length(Entry.rel_path) == 750,
    ))
    prefixes = {r.rel_path for r in rows if legacy_truncated(r)}
    if prefixes:
        logger.warning("STRM legacy_truncated=%d 个路径前缀，跳过孤儿回收", len(prefixes))
    return prefixes


def protected_orphans(root, mode, candidates):
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        prefixes = legacy_prefixes(db, root, mode)
    return {rel for rel in candidates if rel[:750] in prefixes}
