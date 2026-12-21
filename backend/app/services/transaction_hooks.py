"""Run external effects after a successful outer commit has returned its connection."""
import logging

from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)
_QUEUE = "_pending_external_effects"
_COMMITTED = "_committed_external_effects"


def _current(db):
    return db.get_nested_transaction() or db.get_transaction()


def _run(effect):
    try:
        effect()
    except Exception as exc:
        logger.warning("Post-commit callback failed: %s", exc)


def _committed(db):
    # SQLAlchemy also sends after_commit for a released SAVEPOINT. It still
    # owns the connection here and its parent may subsequently roll back.
    tx = _current(db)
    if tx in db.info.get(_QUEUE, {}):
        db.info.setdefault(_COMMITTED, set()).add(tx)


def _ended(db, tx):
    queue = db.info.get(_QUEUE, {})
    callbacks = queue.pop(tx, ())
    if not callbacks or tx not in db.info.get(_COMMITTED, ()):
        return
    db.info[_COMMITTED].discard(tx)
    if tx.parent is not None:
        queue.setdefault(tx.parent, []).extend(callbacks)
        return
    for callback in callbacks:
        _run(callback)


def defer_until_commit(db, callback):
    if not isinstance(db, Session) or not db.in_transaction():
        _run(callback)
        return
    if not event.contains(db, "after_transaction_end", _ended):
        event.listen(db, "after_commit", _committed)
        event.listen(db, "after_transaction_end", _ended)
    db.info.setdefault(_QUEUE, {}).setdefault(_current(db), []).append(callback)
