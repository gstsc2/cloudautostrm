"""每个扫描范围一个私有断点文件，单消费者。无主库连接、无后台线程。

同页的子目录、下一游标和待发微批一起提交。断电后最多重投未确认批次，
不再请求已保存的页。远端已提交但回执丢失时，靠原批号和源版本幂等收敛。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

from .contracts import (
    MAX_BYTES, MAX_ITEMS, ApplyBatchPayload, BatchAck, NeedsResync, ScanScope, StrmProjectionItem, json_byte_count,
)


@dataclass(frozen=True, slots=True)
class Directory:
    fid: str
    path: str


@dataclass(frozen=True, slots=True)
class ListingPage:
    """也可直接传入适配器提供的同字段分页对象。游标须能无损往返 JSON。"""

    items: Sequence[Any]
    next_cursor: Any = None
    terminal: bool = False
    truncated: bool = False
    total_hint: int | None = None
    raw_code: int = 0
    skipped_invalid: int = 0


FetchPage = Callable[[Directory, Any], ListingPage]
ProjectEntry = Callable[[Directory, Any], Directory | StrmProjectionItem | None]


class IncompletePage(ValueError):
    """保留当前游标，等待重试或重新核对扫描范围。"""


def _cursor(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if isinstance(value, bool) or len(raw.encode()) > 65536 or json.loads(raw) != value:
        raise IncompletePage("分页标记无法安全保存")
    return raw


def _check_page(page: ListingPage, count: int, expected: int | None, limit: int) -> int | None:
    code = getattr(page, "raw_code", 0)
    if type(code) is not int or code != 0 or page.truncated is not False or type(page.terminal) is not bool:
        raise IncompletePage("网盘未返回完整的一页")
    if not isinstance(page.items, (list, tuple)) or len(page.items) > limit:
        raise IncompletePage("网盘返回的列表无效或超过每页上限")
    if (page.terminal != (page.next_cursor is None) or not page.terminal and not page.items
            or isinstance(page.next_cursor, str) and not page.next_cursor.strip()):
        raise IncompletePage("翻页标记与结束状态不一致")
    hint = page.total_hint
    if hint is not None:
        if type(hint) is not int or not 0 <= hint < 2**63 or expected not in (None, hint):
            raise IncompletePage("扫描期间目录总数发生变化")
        expected = hint
    total = count + len(page.items)
    if expected is not None and (total > expected or page.terminal and total != expected):
        raise IncompletePage("已收到的文件数与目录总数不符")
    return expected


def _split(scope: ScanScope, items: list[StrmProjectionItem], limit: int) -> Iterator[ApplyBatchPayload]:
    identity = dict(database_instance_uuid=scope.database_instance_uuid,
                    restore_generation_id=scope.restore_generation_id, expected_root_dir=scope.root_path)
    # 预留两个最长标识（可能被 JSON 转义）、批号及外层字段的空间。
    budget = MAX_BYTES - 4096 - 6 * len(scope.root_path.encode())
    remaining = budget
    chunk = []
    for item in items:
        cost = json_byte_count(item) + 1
        if chunk and (len(chunk) == limit or cost > remaining):
            yield ApplyBatchPayload(**identity, batch_id=uuid4().hex, items=tuple(chunk))
            chunk = []
            remaining = budget
        chunk.append(item)
        remaining -= cost
    if chunk:
        yield ApplyBatchPayload(**identity, batch_id=uuid4().hex, items=tuple(chunk))


class CheckpointQueue(AbstractContextManager):
    """按目录先进先出。请为新扫描周期分配新文件，禁止跨恢复代次续扫。"""

    def __init__(self, path: Path, scope: ScanScope, *, batch_size: int = 128, page_limit: int = 5000,
                 max_pages_per_dir: int = 1000000, scan_started_at: datetime | None = None):
        if not 1 <= batch_size <= MAX_ITEMS or page_limit < 1 or max_pages_per_dir < 1:
            raise ValueError("每页条数或每批条数无效")
        self.scope = scope
        self.scan_started_at = scan_started_at or datetime.now(timezone.utc)
        self.batch_size = batch_size
        self.page_limit = page_limit
        self.max_pages_per_dir = max_pages_per_dir
        # 文件放在私有数据目录，待发内容可能含播放凭据。拒绝误用现有业务库。
        path = Path(path)
        if not path.exists():
            path.touch(mode=0o600, exist_ok=False)
        if path.is_symlink() or not path.is_file():
            raise ValueError("请指定普通断点文件")
        self._db = sqlite3.connect(path)
        try:
            self._open()
        except BaseException:
            self.close()
            raise

    def _open(self) -> None:
        db = self._db
        existing = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if existing:
            if ("scan",) not in existing or db.execute("SELECT scope FROM scan").fetchone() != (
                self.scope.model_dump_json(),
            ):
                raise ValueError("断点与当前扫描范围或数据库版本不符")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        if existing:
            with db:
                if "scan_started_at" not in {r[1] for r in db.execute("PRAGMA table_info(scan)")}:
                    # Older cursors have no trustworthy time bound. Force a catch-up from epoch zero.
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("ALTER TABLE scan ADD COLUMN scan_started_at TEXT DEFAULT '1970-01-01T00:00:00+00:00'")
                    db.execute("ALTER TABLE scan ADD COLUMN skipped_invalid INTEGER NOT NULL DEFAULT 0")
                    db.execute("UPDATE outbox SET payload=json_set(payload,'$.expected_root_dir',?)",
                               (self.scope.root_path,))
            self.scan_started_at = datetime.fromisoformat(db.execute("SELECT scan_started_at FROM scan").fetchone()[0])
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE scan(scope TEXT NOT NULL, resync INTEGER NOT NULL DEFAULT 0,
                       scan_started_at TEXT NOT NULL, skipped_invalid INTEGER NOT NULL DEFAULT 0)""")
            db.execute("INSERT INTO scan(scope,scan_started_at) VALUES(?,?)",
                       (self.scope.model_dump_json(), self.scan_started_at.isoformat()))
            db.execute("""CREATE TABLE dirs(
                seq INTEGER PRIMARY KEY, fid TEXT UNIQUE NOT NULL, path TEXT NOT NULL,
                cursor TEXT NOT NULL DEFAULT 'null', received INTEGER NOT NULL DEFAULT 0,
                expected INTEGER, pages INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0)""")
            db.execute("CREATE INDEX pending_dirs ON dirs(seq) WHERE done=0")
            db.execute("INSERT INTO dirs(fid,path) VALUES(?,?)", (self.scope.root_id, self.scope.root_path))
            # 只记当前目录已用过的游标，目录结束即清空。不保存全盘文件清单。
            db.execute("CREATE TABLE cursors(digest BLOB PRIMARY KEY) WITHOUT ROWID")
            db.execute("CREATE TABLE outbox(seq INTEGER PRIMARY KEY, batch_id TEXT UNIQUE, payload TEXT NOT NULL)")

    def close(self) -> None:
        self._db.close()

    def __exit__(self, *args) -> None:
        self.close()

    @property
    def skipped_invalid(self) -> int:
        return self._db.execute("SELECT skipped_invalid FROM scan").fetchone()[0]

    def is_complete(self, scope: ScanScope) -> bool:
        return self._db.execute("""
            SELECT 1 FROM scan WHERE scope=? AND resync=0
              AND NOT EXISTS(SELECT 1 FROM dirs WHERE done=0)
              AND NOT EXISTS(SELECT 1 FROM outbox)
        """, (scope.model_dump_json(),)).fetchone() is not None

    def mark_needs_resync(self) -> None:
        """冻结本轮，保留待发记录供核查。新快照使用全新的扫描周期。"""
        with self._db:
            self._db.execute("UPDATE scan SET resync=1")

    def _stage(self, row: tuple, page: ListingPage, project: ProjectEntry) -> None:
        seq, fid, path, cursor, count, expected, pages = row
        expected = _check_page(page, count, expected, self.page_limit)
        if not page.terminal and pages + 1 >= self.max_pages_per_dir:
            raise IncompletePage("目录页数超过上限，请核对分页是否正常")
        following = _cursor(page.next_cursor)
        directory = Directory(fid, path)
        children, items = [], []
        for entry in page.items:
            result = project(directory, entry)
            if result is None:  # 明确被媒体筛选排除
                continue
            if isinstance(result, Directory) and result.fid and result.path:
                children.append((result.fid, result.path))
            elif isinstance(result, StrmProjectionItem) and result.account_id == self.scope.account_id:
                items.append(result)
            else:
                raise IncompletePage("目录条目无效或账号不符")

        db = self._db
        with db:
            updated = db.execute("""
                UPDATE dirs SET cursor=?,received=?,expected=?,done=?,pages=pages+1
                WHERE seq=? AND cursor=? AND done=0 AND NOT EXISTS(SELECT 1 FROM outbox)
                  AND (SELECT resync FROM scan)=0
            """, (following, count + len(page.items), expected, page.terminal, seq, cursor))
            if updated.rowcount != 1:
                raise RuntimeError("扫描进度已改变，请重新读取断点")
            skipped = getattr(page, "skipped_invalid", 0)
            if skipped:
                db.execute("UPDATE scan SET skipped_invalid=skipped_invalid+?", (skipped,))
            if page.terminal:
                db.execute("DELETE FROM cursors")
            else:
                digest = hashlib.sha256(following.encode()).digest()
                if not db.execute("INSERT OR IGNORE INTO cursors VALUES(?)", (digest,)).rowcount:
                    raise IncompletePage("网盘重复返回已使用的翻页标记")
            db.executemany("INSERT INTO dirs(fid,path) VALUES(?,?) ON CONFLICT(fid) DO NOTHING", children)
            for batch in _split(self.scope, items, self.batch_size):
                db.execute("INSERT INTO outbox(batch_id,payload) VALUES(?,?)",
                           (batch.batch_id, batch.model_dump_json()))

    def acknowledge(self, ack: BatchAck) -> None:
        if ack.needs_resync and not self.scope.snapshot:
            self.mark_needs_resync()
            raise NeedsResync("数据库版本变化，已暂停本次扫描")
        if ack.durable is not True:
            raise ValueError("尚未收到持久确认")
        with self._db:
            removed = self._db.execute("""
                DELETE FROM outbox WHERE batch_id=? AND seq=(SELECT min(seq) FROM outbox)
                    AND (SELECT resync FROM scan)=0
            """, (ack.batch_id,))
            if removed.rowcount != 1:
                raise ValueError("确认的批次与当前待发批次不符")

    def iter_batches(self, fetch: FetchPage, project: ProjectEntry) -> Iterator[ApplyBatchPayload]:
        """每次产出后先 acknowledge 再取下一批。任意中断均可重新打开文件续扫。"""
        while True:
            if self._db.execute("SELECT resync FROM scan").fetchone() != (0,):
                raise NeedsResync("数据库版本变化，请重新扫描")
            pending = self._db.execute("SELECT payload FROM outbox ORDER BY seq LIMIT 1").fetchone()
            if pending:
                batch = ApplyBatchPayload.model_validate_json(pending[0])
                yield batch
                if self._db.execute("SELECT 1 FROM outbox WHERE batch_id=?", (batch.batch_id,)).fetchone():
                    raise RuntimeError("请先确认上一批文件已保存")
                continue
            row = self._db.execute("""
                SELECT seq,fid,path,cursor,received,expected,pages FROM dirs WHERE done=0 ORDER BY seq LIMIT 1
            """).fetchone()
            if row is None:
                return
            page = fetch(Directory(row[1], row[2]), json.loads(row[3]))
            self._stage(row, page, project)

    def deliver(
        self, fetch: FetchPage, project: ProjectEntry, apply_batch: Callable[[ApplyBatchPayload], BatchAck],
    ) -> Iterator[BatchAck]:
        """两个落盘端共用同一个确认边界，失败不推进待发队列。"""
        for batch in self.iter_batches(fetch, project):
            try:
                ack = apply_batch(batch)
            except NeedsResync:
                self.mark_needs_resync()
                raise
            self.acknowledge(ack)
            yield ack
