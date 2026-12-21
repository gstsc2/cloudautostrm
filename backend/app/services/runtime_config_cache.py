"""Small, expiring runtime maps. Never borrow a caller's SQLite transaction."""
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import threading
import time
from weakref import WeakKeyDictionary, ref

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import StaticPool

from app.db.session import session_scope
from app.models.system_config import SystemConfig

logger = logging.getLogger(__name__)


def shared_transaction(engine):
    if engine.dialect.name != "sqlite" or not isinstance(engine.pool, StaticPool):
        return False
    record = vars(engine.pool).get("connection")
    return bool(record and getattr(record.dbapi_connection, "in_transaction", False))


@dataclass
class _Map:
    hydrated: bool = False
    data: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)


class RuntimeConfigCache:
    def __init__(self, key, limit, validate):
        self.key, self.limit, self.validate = key, limit, validate
        self.lock = threading.RLock()
        self.current = ContextVar(key, default=None)
        self.clear()

    def clear(self):
        with self.lock:
            self.current.set(None)
            self.maps = WeakKeyDictionary()
            self.local = _Map()

    def _bounded(self, data):
        now = time.time()
        valid = [(k, value) for k, raw in data.items() if (value := self.validate(k, raw, now)) is not None]
        return dict(valid[-self.limit:])

    def _read(self, db, *, lock=False):
        match = SystemConfig.config_key == self.key
        query = select(SystemConfig).where(match).execution_options(populate_existing=True)
        if lock:
            if db.get_bind().dialect.name == "sqlite":
                db.execute(update(SystemConfig).where(match).values(updated_at=SystemConfig.updated_at))
            query = query.with_for_update()
        row = db.scalar(query)
        try:
            raw = json.loads(row.config_json or "{}") if row else {}
        except ValueError as exc:
            logger.warning("Invalid runtime cache %s: %s", self.key, type(exc).__name__)
            raw = {}
        return row, self._bounded(raw if isinstance(raw, dict) else {})

    def read_current(self, db):
        """Read through the caller's transaction, including other workers' commits."""
        return self._read(db)[1]

    def _write(self, db, changes, merge=None):
        row, data = self._read(db, lock=True)
        for key, value in changes.items():
            previous = data.pop(key, None)
            if merge is not None:
                value = merge(previous, value)
            if value is not None:
                data[key] = value
        data = self._bounded(data)
        if row is None and data:
            row = SystemConfig(config_key=self.key)
            db.add(row)
        if row is not None:
            row.config_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            db.flush([row])
        return data

    def update_in_session(self, db, changes, *, merge=None):
        """Merge under the DB lock and commit with the caller's state transition."""
        from app.db.session import after_session_commit

        self._write(db, changes, merge)
        engine = db.get_bind().engine

        def invalidate():
            with self.lock:
                memory = self.maps.get(engine)
                if memory:
                    memory.hydrated = False
                    for key in changes:
                        memory.pending.pop(key, None)

        after_session_commit(db, invalidate)

    def _sync(self, engine, memory):
        if engine is None or shared_transaction(engine):
            return
        try:
            if memory.pending:
                with session_scope(bind=engine) as writer:
                    data = self._write(writer, memory.pending)
                memory.pending.clear()
            elif not memory.hydrated:
                with session_scope(bind=engine, auto_commit=False) as reader:
                    _, data = self._read(reader)
            else:
                return
            memory.data, memory.hydrated = data, True
        except SQLAlchemyError as exc:
            logger.warning("Runtime cache %s unavailable: %s", self.key, type(exc).__name__)

    def _memory(self, bind):
        if bind is not None:
            self.current.set(ref(bind.engine))
        current = self.current.get()
        engine = current() if current else None
        memory = self.maps.setdefault(engine, _Map()) if engine is not None else self.local
        return engine, memory

    def hydrate(self, bind):
        with self.lock:
            self._sync(*self._memory(bind))

    def get(self, key, *, bind=None):
        with self.lock:
            engine, memory = self._memory(bind)
            self._sync(engine, memory)
            return self.validate(key, memory.data.get(key), time.time())

    def update(self, changes, *, bind=None):
        with self.lock:
            engine, memory = self._memory(bind)
            for key, value in changes.items():
                memory.data.pop(key, None)
                memory.pending.pop(key, None)
                if value is not None:
                    memory.data[key] = value
                if engine is not None:
                    memory.pending[key] = value
            memory.data = self._bounded(memory.data)
            memory.pending = dict(list(memory.pending.items())[-self.limit:])
            self._sync(engine, memory)
