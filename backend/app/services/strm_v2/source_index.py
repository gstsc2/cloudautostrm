"""Durable per-root source versions and acknowledged candidates, including non-winners."""

from collections import defaultdict
from contextlib import contextmanager
from hashlib import sha256
import sqlite3

from sqlalchemy import select

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.services.lsdir_engine.cache_versions import match_paths

from .cache_stream import _INVALID, _project_page, plans_for, source_id
from .checkpoint import _split
from .contracts import NeedsResync, StrmProjectionItem


@contextmanager
def source_index(path):
    if path.is_symlink():
        raise PermissionError("投影清单文件不能是链接")
    path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path)
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS sources(
                id INTEGER PRIMARY KEY, aid INTEGER NOT NULL, sid TEXT NOT NULL, path TEXT NOT NULL,
                signature BLOB NOT NULL, epoch TEXT NOT NULL,
                rel TEXT, item TEXT, seen TEXT, UNIQUE(aid,sid));
            CREATE INDEX IF NOT EXISTS by_output ON sources(rel);
            CREATE INDEX IF NOT EXISTS by_scan ON sources(seen,rel);
            CREATE INDEX IF NOT EXISTS by_input ON sources(aid,path);
        """)
        yield SourceIndex(db)
    finally:
        db.close()


class SourceIndex:
    def __init__(self, db):
        self.db = db

    def version(self, item, path):
        # Hash the actual wire projection including cache version, URL, rank and layout.
        # The hash detects change only. Persist an ordered counter even on A -> B -> A.
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")
        signature = sha256(item.model_dump_json().encode()).digest()
        key = item.account_id, item.source_id
        prev = self.db.execute("SELECT signature,epoch FROM sources WHERE aid=? AND sid=?", key).fetchone()
        epoch = item.source_epoch
        if prev:
            epoch = max(epoch, int(prev[1]) + (signature != prev[0]))
        if epoch >= 1 << 64:
            raise OverflowError("STRM 投影版本超过上限")
        if not prev or signature != prev[0]:
            self.db.execute("""
                INSERT INTO sources(aid,sid,path,signature,epoch) VALUES(?,?,?,?,?)
                ON CONFLICT(aid,sid) DO UPDATE SET path=excluded.path,signature=excluded.signature,epoch=excluded.epoch
            """, (*key, path, signature, str(epoch)))
        return item.model_copy(update={"source_epoch": epoch})

    def candidates(self, rel):
        for (raw,) in self.db.execute("SELECT item FROM sources WHERE rel=?", (rel,)):
            yield StrmProjectionItem.model_validate_json(raw)

    def deliver(self, batch, apply, seen):
        # A pending outbox must not roll the acknowledged index back after a newer scan.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for item in batch.items:
                row = self.db.execute("SELECT epoch FROM sources WHERE aid=? AND sid=?",
                                      (item.account_id, item.source_id)).fetchone()
                if row is None or int(row[0]) != item.source_epoch:
                    raise NeedsResync("投影已变化，需要重新扫描")
            ack = apply(batch)
            if ack.durable is not True or ack.batch_id != batch.batch_id:
                raise ValueError("未收到匹配的持久化回执")
            for item in batch.items:
                rel = item.rel_path if item.op == "upsert" else None
                self.db.execute("UPDATE sources SET rel=?,item=?,seen=? WHERE aid=? AND sid=?",
                                (rel, item.model_dump_json(), seen, item.account_id, item.source_id))
        return ack

    def _checks(self, aids, paths, since, seen):
        # Keyset pages of unseen sources in a completed scope plus competing sources
        # at outputs touched by this scan. A subset scan never retires an entire peer.
        conditions = ["rel IN (SELECT rel FROM sources WHERE seen=?)"]
        args = [seen]
        if paths is None and since is None:
            conditions.append("aid IN (" + ",".join("?" for _ in aids) + ")")
            args.extend(aids)
        elif paths:
            for aid in aids:
                conditions.append("(aid=? AND path IN (" + ",".join("?" for _ in paths) + "))")
                args.extend([aid, *paths])
        else:
            # An incremental may have no cache rows at all after deleting a winner.
            conditions.append("rel IN (SELECT rel FROM sources WHERE rel IS NOT NULL GROUP BY rel HAVING count(*)>1)")
        where = " OR ".join(conditions)
        last = 0
        while True:
            page = self.db.execute(f"""
                SELECT id,aid,sid,path,item FROM sources WHERE id>? AND rel IS NOT NULL
                AND seen<>? AND ({where}) ORDER BY id LIMIT 256
            """, (last, seen, *args)).fetchall()
            if not page:
                return
            last = page[-1][0]
            groups = defaultdict(list)
            for _, aid, sid, path, raw in page:
                groups[aid].append((sid, path, raw))
            yield groups

    def _missing(self, db, groups):
        for aid, group in groups.items():
            fids = [sid for sid, _, _ in group if not sid.startswith("path:")]
            keys = [path for sid, path, _ in group if sid.startswith("path:")]
            rows = db.execute(select(Cache.fid, Cache.full_path, Cache.full_path_overflow).where(
                Cache.account_id == aid, Cache.is_dir.is_(False),
                Cache.fid.in_(fids) | match_paths(db, keys)))
            present = {source_id(row) for row in rows}
            for sid, path, raw in group:
                if sid not in present:
                    old = StrmProjectionItem.model_validate_json(raw)
                    yield old.model_copy(update=dict(op="delete", strm_content="")), path

    def _survivors(self, db, rel, plans, config):
        for candidate in self.candidates(rel):
            aid, sid = candidate.account_id, candidate.source_id
            if aid not in plans:
                account = db.get(DriveAccount, aid)
                if not account or not account.enabled or account.runtime_status != "active":
                    continue
                plans[aid] = next(plans_for(db, [account], config), None)
            if plans[aid] is None:
                continue
            if sid.startswith("path:"):
                path, = self.db.execute("SELECT path FROM sources WHERE aid=? AND sid=?", (aid, sid)).fetchone()
                match = match_paths(db, [path])
            else:
                match = Cache.fid == sid
            row = db.scalar(select(Cache).where(Cache.account_id == aid, match, Cache.is_dir.is_(False))
                            .execution_options(populate_existing=True).limit(1))
            if row is None or source_id(row) != sid:
                continue
            item = next(_project_page(plans[aid], config, [row]))
            if item is _INVALID:
                raise ValueError("候选文件投影无效")
            if item and item.rel_path == rel:
                yield item, row.full_path_overflow or row.full_path

    def reconcile(self, db, plans, config, scope, seen, paths, since, apply, batch_size, stats, cancel_event):
        by_id = {p.account.id: p for p in plans}
        for groups in self._checks(tuple(by_id), paths, since, seen):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("STRM 发布已取消")
            missing = defaultdict(list)
            for item, path in self._missing(db, groups):
                missing[item.rel_path].append((item, path))
            for rel, retired in missing.items():
                # A logical retirement never authorizes unlink or quarantine.
                try:
                    survivors = list(self._survivors(db, rel, by_id, config))
                except ValueError:
                    stats["skipped_invalid"] += 1
                    stats["incomplete"] = True
                    return
                with self.db:
                    items = [self.version(item, path) for item, path in retired + survivors]
                for batch in _split(scope, items, batch_size):
                    ack = self.deliver(batch, apply, seen)
                    stats["batches"] += 1
                    yield ack
                stats["retired"] += len(retired)
