"""Shared-layout preview uses the same bounded probes as incremental writes."""

import logging

from app.services.dl302_strm_parts.ownership import Ownership

logger = logging.getLogger(__name__)


def flat_other_replica_exists(db, *, account, config, output_subdir, rel_strm_path, ext_allowed_fn):
    try:
        owners = Ownership(db, config, account)
        from .prune_safety import uncertain_replica
        return uncertain_replica(owners, account.id, rel_strm_path) or any(owners.winner(rel_strm_path, skip_account=account.id, protection_only=guard)
                   for guard in (False, True))
    except Exception as exc:
        logger.warning("STRM 副本核验失败，保留现有文件 (%s)", type(exc).__name__)
        return True
