"""Private per-generation checkpoint files and OSS ownership proofs."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from app.core.path_utils import ensure_world_readable_dir

from .cache_stream import cache_pages
from .checkpoint import CheckpointQueue
from .contracts import NeedsResync, ScanScope, StrmProjectionItem, get_scope_scan_completeness
from .oss_fallback_writer import OssFallbackWriter


def fingerprint(*values):
    raw = json.dumps(values, sort_keys=True, default=str, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()


@contextmanager
def oss_writer(root: Path, state: Path, identity, index):
    """Commit ownership only after the entire batch has reached durable storage."""
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (root, *root.parents)):
        raise PermissionError("媒体根目录不能经过链接")
    if not root.exists():
        ensure_world_readable_dir(root)
    path = state / (fingerprint(str(root.resolve()), identity) + ".owners")
    if path.is_symlink():
        raise PermissionError("清单文件不能是链接")
    path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS owners(path TEXT PRIMARY KEY, item TEXT NOT NULL)")

        def previous(rel):
            row = db.execute("SELECT item FROM owners WHERE path=?", (rel,)).fetchone()
            return StrmProjectionItem.model_validate_json(row[0]) if row else None

        def record(item):
            db.execute("INSERT OR REPLACE INTO owners VALUES (?,?)", (item.rel_path, item.model_dump_json()))

        writer = OssFallbackWriter(root, previous=previous, record=record, candidates=index.candidates)

        def apply(batch):
            with db:
                return writer.apply_batch(batch)

        yield apply
    finally:
        db.close()


def plan_key(plan):
    sources = [(s.scan_base_path, sorted(s.allowed_exts), s.use_full_path_for_url) for s in plan.sources]
    return fingerprint(plan.account, sources, plan.rules, plan.excluded)


@contextmanager
def checkpoint(state, identity, plan, config, *, snapshot, since, paths, batch_size, page_size, engine, scan_started_at):
    key = fingerprint(identity, engine, plan_key(plan), config, snapshot, since, paths)
    scope = ScanScope(**identity.model_dump(), account_id=plan.account.id, scan_id=key,
                      root_id="cache", root_path=config["strm_root_dir"], snapshot=snapshot)
    path = state / (key + ".sqlite")
    # Keep the original payload and UUID on lost receipts. Never replay an outbox
    # across a reset, a target change, or a different database generation.
    discard = False
    try:
        with CheckpointQueue(path, scope, batch_size=batch_size, page_limit=page_size,
                             scan_started_at=scan_started_at) as queue:
            yield queue
            discard = queue.is_complete(scope)
    except NeedsResync:
        discard = True
        raise
    finally:
        if discard:
            path.unlink(missing_ok=True)


def stream_accounts(db, plans, identity, config, *, state, apply, engine, snapshot, since, paths,
                    batch_size, page_size, cancel_event, progress, cleanup, scope_key, index, scan_complete):
    started = datetime.now(timezone.utc)
    stats = dict(scope_key=scope_key, engine=engine, resynced=snapshot, accepted=0, ignored=0, batches=0, quarantined=0,
                 candidates=0, retired=0, skipped_invalid=0, incomplete=not scan_complete, account_breakdown=[])
    changed = set()
    pending = []
    with ExitStack() as stack:
        for plan in plans:
            work = checkpoint(state, identity, plan, config, snapshot=snapshot, since=since, paths=paths,
                              batch_size=batch_size, page_size=page_size, engine=engine, scan_started_at=started)
            queue = stack.enter_context(work)
            started = min(started, queue.scan_started_at)
            fetch = cache_pages(db, plan, config, page_size=page_size, since=since, paths=paths,
                                cancel_event=cancel_event, index=index)
            before = stats["candidates"]

            def deliver(batch):
                return index.deliver(batch, apply, started.isoformat())

            for ack in queue.deliver(fetch, lambda _, item: item, deliver):
                stats["batches"] += 1
                stats["accepted"] += ack.accepted
                stats["ignored"] += ack.ignored
                stats["candidates"] += ack.accepted + ack.ignored
                if len(changed) < 512:
                    changed.update(ack.committed_dirs[:512 - len(changed)])
                if progress:
                    progress(stats["candidates"])
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("STRM 发布已取消")
            if not queue.is_complete(queue.scope):
                raise RuntimeError("STRM 扫描未完成")
            stats["account_breakdown"].append(dict(account_id=plan.account.id, name=plan.account.name,
                                                   generated=stats["candidates"] - before))
            stats["skipped_invalid"] += queue.skipped_invalid
            pending.append(queue)
        stats["scan_started_at"] = started.isoformat()
        stats["incomplete"] |= bool(stats["skipped_invalid"])
        if pending and not stats["incomplete"]:
            for ack in index.reconcile(db, plans, config, pending[0].scope, stats["scan_started_at"],
                                       paths, since, apply, batch_size, stats, cancel_event):
                changed.update(ack.committed_dirs[:512 - len(changed)])
        # A reset from a later account must also veto cleanup of the earlier accounts.
        for queue in pending:
            if cleanup and not stats["incomplete"] and get_scope_scan_completeness(queue, queue.scope):
                stats["quarantined"] += cleanup(queue)
    stats["committed_dirs"] = sorted(changed)
    return stats


def quarantine_candidates(client, candidates, lookup, moved_since_scan):
    """Only retired entries from the engine are candidates. Cache misses are never proof."""
    def cleanup(queue):
        count = 0
        for item in candidates.get(queue.scope.account_id, ()):
            ack = client.quarantine(item, scope=queue.scope, reader=queue, batch_id=uuid4().hex,
                                    lookup=lookup, moved_since_scan=moved_since_scan)
            count += int(ack is not None)
        return count

    return cleanup
