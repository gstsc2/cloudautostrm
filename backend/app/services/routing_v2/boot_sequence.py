"""Allocate one durable control-plane sequence per database and process boot."""
from threading import Lock
from weakref import WeakKeyDictionary

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.system_config import SystemConfig

_KEY = "routing_v2_boot_seq"
_lock = Lock()
_issued = WeakKeyDictionary()


def _allocate(engine):
    # This dedicated session only reserves the boot sequence, including SQLite's lock update.
    with Session(engine, info={"_skip_generation_write_hook": True}) as writer, writer.begin():
        match = SystemConfig.config_key == _KEY
        # Acquire SQLite's writer lock before reading. MySQL locks the row
        # with FOR UPDATE. config_json is encrypted, so increment it in Python.
        if engine.dialect.name == "sqlite":
            writer.execute(update(SystemConfig).where(match).values(config_key=_KEY))
        row = writer.scalar(select(SystemConfig).where(match).with_for_update())
        if row is None:
            writer.add(SystemConfig(config_key=_KEY, config_json="1"))
            return 1
        previous = int(row.config_json)
        if not 0 < previous < 2**63 - 1:
            raise ValueError("Invalid control boot sequence")
        row.config_json = str(previous + 1)
        return previous + 1


def boot_sequence(engine, boot_id):
    with _lock:
        cached = _issued.get(engine)
        if cached and cached[0] == boot_id:
            return cached[1]
        try:
            seq = _allocate(engine)
        except IntegrityError:
            # Concurrent first insert on an empty store.
            seq = _allocate(engine)
        _issued[engine] = (boot_id, seq)
        return seq
