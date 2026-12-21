"""Shared fail-closed evidence for cache-based deletion."""
from datetime import datetime, timedelta, timezone
import unicodedata

from sqlalchemy import func, select

from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache


def canonical(rel):
    return unicodedata.normalize("NFC", rel)


def cliff(previous, current):
    return previous >= 10 and current * 2 <= previous


def cache_risks(db, account, sources, *, require_recent=False):
    from app.extensions.runtime.drive_op import account_health_gatekeeper
    from app.services.cache_freshness_coordinator import has_pending_dirty_dirs
    from app.services.drive_account_lsdir_scan import is_account_scan_running, scan_is_complete

    aid, drive = account.id, account.drive_type
    if is_account_scan_running(aid):
        yield "scan_running"
    if not scan_is_complete(account_id=aid, drive_type=drive):
        yield "scan_incomplete"
    if has_pending_dirty_dirs(aid):
        yield "dirty_dirs"
    if any(e["active"] and e["drive_type"] == drive for e in account_health_gatekeeper.snapshot_protocol_drift()):
        yield "protocol_drift"
    from app.services.dl302_settings import (
        DL302_ACCOUNT_STATIC_LSDIR_CACHE_PATH_KEY, _load_drive_account_config, _normalize_account_posix_path,
    )
    from app.services.drive_account_lsdir_static_state import load_lsdir_scan_state
    static = _normalize_account_posix_path(_load_drive_account_config(account).get(DL302_ACCOUNT_STATIC_LSDIR_CACHE_PATH_KEY))
    state = load_lsdir_scan_state(aid, drive) or {}
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    for base in dict.fromkeys(src.scan_base_path.rstrip("/") or "/" for src in sources):
        prefix = base.rstrip("/") + "/"
        criteria = [Cache.account_id == aid, Cache.is_dir.is_(False), Cache.full_path.startswith(prefix, autoescape=True)]
        dynamic = require_recent and (not static or base != static)
        if dynamic and static and static.startswith(prefix):
            criteria.append(~Cache.full_path.startswith(static.rstrip("/") + "/", autoescape=True))
        oldest = db.scalar(select(func.min(Cache.scanned_at)).where(*criteria))
        if oldest is None:
            yield f"empty_cache:{base}"
        elif dynamic:
            # Legacy accounts have no checkpoint. A single targeted update must never renew a whole root.
            completed = state.get("completed_at")
            if completed or state.get("status") == "completed":
                try:
                    stamp = datetime.fromisoformat(completed)
                    if stamp.tzinfo:
                        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
                    oldest = min(oldest.replace(tzinfo=None), stamp)
                except (TypeError, ValueError):
                    yield f"invalid_scan_time:{base}"
            if oldest.replace(tzinfo=None) < cutoff:
                yield f"stale_cache:{base}"


def uncertain_replica(owners, aid, rel):
    from app.services import dl302_strm as strm
    from app.services.dl302_settings import extract_strm_preserve_scan_root
    from app.services.dl302_strm_parts.streaming_writer import scope_scan_output

    for other, acc in owners.accounts.items():
        if other == aid:
            continue
        for src in owners.sources[other]:
            scoped = scope_scan_output(strm.extract_dl302_strm_output_subdir(acc), src.scan_base_path,
                                       "_", extract_strm_preserve_scan_root(acc))
            prefix = "/".join(strm._safe_strm_path_parts(scoped.strip("/").split("/")))[:-1]
            if canonical(rel).casefold().startswith(canonical(prefix).casefold()) and (
                    other in owners.protection_only or any(cache_risks(owners.db, acc, [src], require_recent=True))):
                return True
    return False


def unsafe_result(dry_run, reason, unsafe=()):
    return dict(ok=False, dry_run=dry_run, reason=reason, unsafe_accounts=list(unsafe), expected_count=0,
                disk_count=0, orphan_count=0, trashed_count=0, orphans=[], message="缓存、清单或回收路径不安全，已中止孤儿清理")


def plan_orphans(root, expected, manifest, quarantined, prefix):
    from app.services import dl302_strm as strm
    disk = external = 0
    candidates = []
    for path, rel in strm.iter_safe_strm_files(root):
        if ".trash" in path.parts:
            continue
        disk += 1
        if canonical(rel) in expected or rel[:750] in quarantined:
            continue
        if rel not in manifest and not strm._is_owned_unmanaged_strm_file(root, rel, prefix_url=prefix):
            external += 1
            continue
        candidates.append((path, rel))
    return disk, external, candidates
