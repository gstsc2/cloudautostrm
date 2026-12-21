"""Read one account in primary-key order. Only one page of media is retained."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256

from sqlalchemy import select

from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.services import dl302_strm as strm
from app.services.dl302_strm_parts.ownership import account_rank, source_rank
from app.services.library_episode_dedup_targets import load_sync_fake_exts, strip_sync_fake_ext
from app.services.lsdir_engine.cache_versions import match_paths
from app.services.storage_identity import real_fid

from .checkpoint import ListingPage
from .projector import ProjectionAccount, project_strm


@dataclass(frozen=True)
class Plan:
    account: ProjectionAccount
    sources: tuple
    excluded: tuple[str, ...]
    rules: tuple


def plans_for(db, accounts, config):
    rules = load_sync_fake_exts(db, [a.id for a in accounts])
    for account in sorted(accounts, key=account_rank):
        sources = tuple(strm.list_account_strm_sources(config, account))
        if not sources:
            continue
        if config.get("strm_mode") == "independent" and not strm._drive_route_for(
            account.drive_type, dl2_drives=config.get("dl2_strm_drives")
        ):
            continue
        bases = {s.scan_base_path for s in sources}
        cfg = strm._load_account_config(account)
        transfer_paths = (strm._normalize_posix_dir(cfg.get(key))
                          for key in ("default_transfer_dir", "transfer_dir", "offline_dir"))
        excluded = tuple(base + "/" for base in transfer_paths if base != "/" and base not in bases)
        yield Plan(ProjectionAccount.from_account(account), sources, excluded, tuple(rules.get(account.id, ())))


def _media_source(plan, path):
    if strm.is_staging_path(path) or path.startswith(("/_回收/", *plan.excluded)):
        return None
    media = strip_sync_fake_ext(path, plan.rules, strm._VIDEO_EXTS)
    for source in plan.sources:
        if strm._is_allowed_media_file_path(media, source.allowed_exts):
            relative = strm._to_relative_media_path(path, source.scan_base_path)
            if relative and relative != "/":
                return source, relative
    return None


def _unix(updated: datetime | None) -> int:
    if updated is None:
        return 0
    return int((updated if updated.tzinfo else updated.replace(tzinfo=timezone.utc)).timestamp())


_INVALID = object()


def source_id(row):
    if real_fid(row.fid):
        return row.fid
    path = row.full_path_overflow or row.full_path
    return "path:" + sha256(path.encode()).hexdigest()


def _project_page(plan, config, rows):
    selected, cas = [], []
    for row in rows:
        path = row.full_path_overflow or row.full_path
        match = _media_source(plan, path)
        if match:
            source, rel = match
            selected.append((row, source, path, rel))
            if path.lower().endswith(".cas"):
                cas.append((path, rel))
        else:
            selected.append(None)
    playable = strm._are_cas_files_playable_locally_batch(cas, config.get("cas_root_dir") or "")
    for entry in selected:
        if entry is None:
            yield None
            continue
        row, source, path, rel = entry
        is_cas = path.lower().endswith(".cas")
        if is_cas and not playable.get((path, rel)):
            yield None
            continue
        fid = row.fid if real_fid(row.fid) else ""
        try:
            yield project_strm(
                plan.account, config, full_path=path, scan_base_path=source.scan_base_path,
                use_full_path_for_url=source.use_full_path_for_url, source_epoch=row.source_epoch,
                source_id=source_id(row), fid=fid,
                pick_code=row.pick_code or "", size=max(0, row.size or 0),
                quality_score=-source_rank(config, is_cas), updated_unix=_unix(row.updated_at_remote),
            )
        except (ValueError, OverflowError, OSError):
            # Invalid components, oversized identifiers/URLs and unrepresentable timestamps
            # affect this row only. Preserve its place in the page and veto cleanup.
            yield _INVALID


def cache_pages(db, plan, config, *, page_size, since, paths, cancel_event, index):
    query = select(Cache.id, Cache.full_path, Cache.full_path_overflow, Cache.fid, Cache.pick_code,
                   Cache.size, Cache.source_epoch, Cache.updated_at_remote).where(
        Cache.account_id == plan.account.id, Cache.is_dir.is_(False))
    if since is not None:
        query = query.where(Cache.scanned_at >= since)
    if paths is not None:
        query = query.where(match_paths(db, paths))

    def fetch(_directory, cursor):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("STRM 发布已取消")
        rows = db.execute(query.where(Cache.id > (cursor or 0)).order_by(Cache.id).limit(page_size)).all()
        terminal = len(rows) < page_size
        # A page wholly rejected by the media filter must still advance its cursor.
        items = list(_project_page(plan, config, rows))
        # Persist reservations before staging the outbox, including lost-ACK retries.
        with index.db:
            for i, (row, item) in enumerate(zip(rows, items)):
                if item is not None and item is not _INVALID:
                    items[i] = index.version(item, row.full_path_overflow or row.full_path)
        return ListingPage([None if item is _INVALID else item for item in items],
                           next_cursor=None if terminal else rows[-1].id, terminal=terminal,
                           skipped_invalid=items.count(_INVALID))

    return fetch
