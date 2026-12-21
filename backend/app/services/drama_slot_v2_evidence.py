"""Read whole-task peer identities for just the FIDs being migrated."""
from collections import defaultdict
from dataclasses import asdict

from sqlalchemy import select, tuple_

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.services.canonical_episode_slot import anchored
from app.services.drama_migration_contracts import get_scope_scan_completeness
from app.services.drive_account_lsdir_static_state import load_scan_state_readonly
from app.services.drama_slot_v2_store import Legacy, Slot


def exact_files(db, keys, *, lock=False):
    ordered = sorted(keys)
    for offset in range(0, len(ordered), 200):
        batch = set(ordered[offset:offset + 200])
        stmt = select(Cache).where(Cache.is_dir.is_(False),
                                   tuple_(Cache.account_id, Cache.fid).in_(batch)).order_by(Cache.id)
        if lock:
            stmt = stmt.with_for_update()
        for file in db.scalars(stmt.execution_options(populate_existing=True)):
            if (file.account_id, file.fid) in batch:
                yield file


def cutover_evidence(db, task, rows, *, lock, max_files):
    """Check scan coverage independently of whether any cache entry happens to exist."""
    keys = {(r.account_id, r.fid) for r in rows if anchored(r.account_id, r.fid)}
    accounts = sorted({key[0] for key in keys})
    snapshots, files = {}, defaultdict(list)
    complete = bool(keys and task.savepath and task.savepath.strip())
    for start in range(0, len(accounts), 200):
        stmt = (select(DriveAccount.id, DriveAccount.name, DriveAccount.drive_type, DriveAccount.enabled,
                       DriveAccount.credential_epoch, DriveAccount.runtime_status)
                .where(DriveAccount.id.in_(accounts[start:start + 200])).order_by(DriveAccount.id))
        for acc in db.execute(stmt.with_for_update() if lock else stmt):
            scan = get_scope_scan_completeness(db, account_id=acc.id, scope_path=task.savepath)
            journals = [load_scan_state_readonly(acc.id, acc.drive_type, static=k) for k in (False, True)]
            snapshots[acc.id] = dict(account=dict(acc._mapping), scan=asdict(scan), journals=journals)
            if not scan.complete or not acc.enabled:
                complete = False
    for count, file in enumerate(exact_files(db, keys, lock=lock), 1):
        if count > max_files:
            from app.services.drama_slot_cutover_fence import reject
            reject("CUTOVER_BUDGET_EXCEEDED")
        files[file.account_id, file.fid].append(file)
        source = snapshots.get(file.account_id)
        if not source or not file.full_path.startswith(source["scan"]["scope_path"].rstrip("/") + "/"):
            complete = False
        elif file.drive_type and file.drive_type.lower() != source["account"]["drive_type"].lower():
            complete = False
    return files, snapshots, complete and len(snapshots) == len(accounts) and keys == files.keys()


def collect_evidence(db, tid, rows):
    cache, peers, live = defaultdict(list), defaultdict(set), defaultdict(list)
    keys = {(r.account_id, r.fid) for r in rows if anchored(r.account_id, r.fid)}
    # The old organizer also emitted a shared final FID with no account at all.
    unknown = {r.fid for r in rows if not r.account_id and r.fid}
    if unknown:
        for fid, sn, ep, variant in db.execute(select(Legacy.fid, Legacy.season, Legacy.episode, Legacy.content_variant).where(
                Legacy.task_id == tid, Legacy.account_id.is_(None), Legacy.fid.in_(unknown))):
            peers[None, fid].add((sn, ep, variant))
    if keys:
        for file in exact_files(db, keys):
            cache[file.account_id, file.fid].append(file)
    ordered = sorted(keys)
    for start in range(0, len(ordered), 200):
        keys = set(ordered[start:start + 200])
        for row in db.execute(select(Legacy.account_id, Legacy.fid, Legacy.season, Legacy.episode,
                                     Legacy.content_variant).where(
                Legacy.task_id == tid, tuple_(Legacy.account_id, Legacy.fid).in_(keys))):
            if (row.account_id, row.fid) in keys:
                peers[row.account_id, row.fid].add((row.season, row.episode, row.content_variant))
        for row in db.scalars(select(Slot).where(Slot.task_id == tid, Slot.source_kind != "backfill",
                              tuple_(Slot.account_id, Slot.fid).in_(keys))):
            if (row.account_id, row.fid) in keys:
                live[row.account_id, row.fid].append(row)
    return cache, peers, live


def incompatible_replicas(db, tid, account_id, rows, pending):
    """A pack is one live span. Its legacy projection may have one row per episode."""
    spans = defaultdict(set)
    for r in rows:
        if r["verification_state"] == "verified":
            spans[r["fid"]].add((r["season"], r["episode"], r["episode_end"], r["content_variant"]))
    ids = list(spans)
    previous, shared = [], set()
    for offset in range(0, len(ids), 400):
        chunk = ids[offset:offset + 400]
        stmt = select(Slot).where(Slot.task_id == tid, Slot.account_id == account_id, Slot.fid.in_(chunk))
        for slot in db.scalars(stmt.execution_options(populate_existing=True)):
            if slot.fid in spans:  # Provider IDs are case-sensitive even under MySQL's default collation.
                spans[slot.fid].add((slot.season, slot.episode, slot.episode_end, slot.content_variant))
                previous.append(slot)
        if pending:
            stmt = select(Legacy.fid, Legacy.season, Legacy.episode, Legacy.content_variant).where(
                Legacy.task_id == tid, Legacy.account_id == account_id, Legacy.fid.in_(chunk))
            for fid, sn, ep, variant in db.execute(stmt):
                if fid in spans and not any(s == sn and v == variant and a <= ep <= b
                                            for s, a, b, v in spans[fid] if a and b):
                    shared.add(fid)
    shared.update(fid for fid, group in spans.items() if len(group) > 1)
    return shared, previous
