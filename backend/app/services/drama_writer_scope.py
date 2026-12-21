"""Durable writer admission across remote I/O and detached callback sessions."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import json
import logging
import posixpath
from threading import Event, Thread

from sqlalchemy import event, or_, select
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.models.task import Task
from app.services import drama_slot_cutover_fence as fence

_scheduled = ContextVar("scheduled_drama", default=None)
_current = ContextVar("drama_writers", default=None)
_transfer = ContextVar("drama_transfer", default=None)
logger = logging.getLogger(__name__)


@contextmanager
def scheduled_execution(task):
    token = _scheduled.set(_binding(task))
    try:
        yield
    finally:
        _scheduled.reset(token)


def _binding(task):
    from app.services.drama_start_anchor import binding_version

    return task.id, task.task_uid, task.shareurl, binding_version(task), task.account_name, task.savepath


def check_scheduled_task(db, expected):
    current = db.execute(select(Task.id, Task.task_uid, Task.shareurl, Task.extra_json, Task.account_name, Task.savepath)
                         .where(Task.id == expected[0], Task.task_type == "drama", Task.enabled.is_(True))).first()
    if not current or _binding(current) != expected:
        from app.extensions.runtime.drama_orchestrator.common import SkipTask
        raise SkipTask("任务已暂停、删除或绑定已变更，取消排队转存")


class Writers(ExitStack):
    scheduled = None

    def __init__(self):
        super().__init__()
        self.tickets = {}

    def admit(self, bind, identities, kind):
        self.scheduled = _scheduled.get()
        acquired = []
        with Session(bind) as owner:
            for tid, uid in sorted(set(identities)):
                if tid in self.tickets:
                    if self.tickets[tid][1].task_uid != uid:
                        fence.reject("ORPHAN_TASK_ROW")
                    continue
                ticket = fence.acquire_writer_lease(owner, tid, kind, task_uid=uid)
                self.tickets[tid] = bind, ticket
                acquired.append(ticket)
                self.callback(_release, bind, ticket)
        if acquired:
            stop = Event()
            worker = Thread(target=_heartbeat, args=(bind, acquired, stop), daemon=True, name="slot-writer")
            worker.start()
            self.callback(worker.join)
            self.callback(stop.set)
        self.validate()

    def validate(self, *, continuing=None):
        for bind, ticket in self.tickets.values():
            with Session(bind) as db:
                fence.validate_writer_lease(db, ticket, continuing=ticket.task_id == continuing)
                if self.scheduled and ticket.task_id == self.scheduled[0]:
                    check_scheduled_task(db, self.scheduled)


def _release(bind, ticket):
    with Session(bind) as db:
        fence.release_writer_lease(db, ticket)


def _heartbeat(bind, tickets, stop):
    while not stop.wait(fence.HEARTBEAT_SECONDS):
        try:
            with Session(bind) as db:
                for ticket in tickets:
                    fence.heartbeat_writer_lease(db, ticket)
        except Exception as exc:
            logger.warning("Slot writer heartbeat failed (%s)", type(exc).__name__)
            return  # Subsequent calls must still pass durable validation.


@contextmanager
def writer_scope():
    existing = _current.get()
    if existing is not None:
        yield existing
        return
    with Writers() as writers:
        token = _current.set(writers)
        try:
            yield writers
        finally:
            _current.reset(token)


@contextmanager
def task_writer(db, task, kind, *, factory=SessionLocal):
    tid = getattr(task, "id", None)
    if not tid or getattr(task, "task_type", None) != "drama":
        yield
        return
    with writer_scope() as writers:
        if db is None:
            with factory() as reader:
                bind = reader.get_bind()
        else:
            bind = db.get_bind()
        writers.admit(bind, [(tid, task.task_uid)], kind)
        yield


def _runtime_account(db, task, data):
    selected = data.get("_runtime_account_name") or data.get("account_name")
    return fence.destination_account(db, selected or task.account_name, task.shareurl)


def bind_runtime_destination(task, data, savepath):
    """The policy runs in a read-only session. Commit the lease before exposing a new target."""
    writers = _current.get()
    tid = getattr(task, "id", None)
    if not writers or tid not in writers.tickets:
        return
    bind, ticket = writers.tickets[tid]
    if ticket.task_uid != task.task_uid:
        fence.reject("WRITER_LEASE_LOST", 423)
    with Session(bind) as db, db.begin():
        destination = fence._destination(_runtime_account(db, task, data), savepath)
        if ticket.owner_token[32:] != destination:
            fence.bind_writer_lease(db, ticket)
            fence.rebind_destination(db, ticket, task, runtime_destination=destination)


def _supersede_receipts(task, entries, previous):
    """The legacy merger keeps the first receipt per name pair. Give verified saves priority."""
    from app.extensions.runtime.task_executor_parts.history_and_state import _safe_json_list

    def key(item):
        return (str(item.get("relative_dir") or "").strip().strip("/"),
                str(item.get("origin_name") or "").strip(), str(item.get("target_name") or "").strip())

    current = {key(item) for item in entries if item.get("saved_fid")}
    # A rename must also retire this run's original name, even for path-based FIDs.
    renamed = {(key(item), item["saved_fid"]) for item in previous}
    history = _safe_json_list(task.transferred_history_json)
    kept = [item for item in history if isinstance(item, dict) and key(item) not in current
            and (key(item), str(item.get("saved_fid") or "")) not in renamed]
    if len(kept) != len(history):
        task.transferred_history_json = json.dumps(kept, ensure_ascii=False)


def persist_batch_history(data, entries, *, previous=()):
    """Finish accounting on the admitted writer's engine, including while rollback drains it."""
    from types import SimpleNamespace
    from app.extensions.runtime.task_executor_parts.history_and_state import TaskStateHelpersMixin
    from app.models.drive_account import DriveAccount

    writers = _current.get()
    sequence = _transfer.get()
    tid = data.get("task_id") or (sequence and sequence[0])
    if not entries or not writers or tid not in writers.tickets or data.get("_cross_drive_trial"):
        return
    bind, ticket = writers.tickets[tid]
    with Session(bind) as db, db.begin():
        guard_callbacks(db, [tid])
        task = db.get(Task, tid, with_for_update=True)
        if not task or task.task_uid != ticket.task_uid or data.get("task_uid", task.task_uid) != task.task_uid:
            fence.reject("WRITER_LEASE_LOST", 423)
        aid = data.get("_runtime_account_id")
        name = _runtime_account(db, task, data)
        path = data.get("savepath", task.savepath)
        if fence._destination(name, path) != ticket.owner_token[32:]:
            fence.reject("WRITER_LEASE_LOST", 423)
        if name:
            current = db.scalar(select(DriveAccount.id).where(DriveAccount.name == name))
            if aid and aid != current:
                fence.reject("WRITER_LEASE_LOST", 423)
            aid = current
        _supersede_receipts(task, entries, previous)
        tree = SimpleNamespace(_transferred_history_entries=entries)
        TaskStateHelpersMixin()._persist_transferred_history(task=task, tree=tree, account_id=aid, session=db)


def committed_link_change(db, task, old_version, new_version):
    """Only the executing writer may advance its own expected generation, on outer commit."""
    writers = _current.get()
    expected = writers.scheduled if writers else None
    if (not expected or expected[:2] != (task.id, task.task_uid) or expected[3:] != (
            old_version, task.account_name, task.savepath) or new_version != old_version + 1):
        return
    if task.id not in writers.tickets or writers.tickets[task.id][0] is not db.get_bind():
        return
    from app.db.session import after_session_commit

    updated = _binding(task)

    def advance():
        if _current.get() is writers and writers.scheduled == expected and _scheduled.get() == expected:
            writers.scheduled = updated
            _scheduled.set(updated)

    after_session_commit(db, advance)


def guard_link_destination(db, task):
    """Serialize background switches with admission, including leases awaiting a full scan."""
    guard_callbacks(db, [task.id])
    writers = _current.get()
    owned = writers and writers.tickets.get(task.id)
    bind, ticket = owned or (None, None)
    if ticket and (bind is not db.get_bind() or ticket.task_uid != task.task_uid):
        fence.reject("WRITER_LEASE_LOST", 423)
    fence.guard_other_leases(db, task.id, ticket)
    return ticket


def finalize_link_destination(db, task):
    """Account selection and path reanchoring follow the link version bump in the same transaction."""
    from app.db.session import after_session_commit

    ticket = guard_link_destination(db, task)
    if not ticket:
        return
    writers = _current.get()
    fence.rebind_destination(db, ticket, task)
    updated = _binding(task)

    def advance():
        current = writers.scheduled
        if (_current.get() is writers and current and current == _scheduled.get()
                and current[:4] == updated[:4]):
            writers.scheduled = updated
            _scheduled.set(updated)

    after_session_commit(db, advance)


class _UCTransfer:
    """Wrap only this execution's UC move. The shared account adapter stays unchanged."""

    def __init__(self, adapter):
        self.adapter = adapter

    def __getattr__(self, name):
        return getattr(self.adapter, name)

    def move_files_to_target(self, *args, **kwargs):
        validate_remote_write()
        return self.adapter.move_files_to_target(*args, **kwargs)


@contextmanager
def transfer_sequence(task_id, adapter):
    token = _transfer.set((task_id, False))
    try:
        if getattr(adapter, "DRIVE_TYPE", "") == "uc" and hasattr(adapter, "move_files_to_target"):
            adapter = _UCTransfer(adapter)
        yield adapter
    finally:
        _transfer.reset(token)


def validate_remote_write(writers=None):
    writers = writers or _current.get()
    if writers:
        sequence = _transfer.get()
        writers.validate(continuing=sequence[0] if sequence and sequence[1] else None)
        if sequence:
            _transfer.set((sequence[0], True))


def _unbind(bindings, ticket):
    if bindings.get(ticket.task_id) is ticket:
        bindings.pop(ticket.task_id)


def bind_callbacks(db, writers=None):
    writers = writers or _current.get()
    if writers:
        for bind, ticket in writers.tickets.values():
            if bind is db.get_bind():
                bindings = db.info.setdefault("slot_writer_leases", {})
                if bindings.get(ticket.task_id) is not ticket:
                    fence.bind_writer_lease(db, ticket)
                    writers.callback(_unbind, bindings, ticket)


def guard_callbacks(db, tids):
    bind_callbacks(db)
    with db.no_autoflush:
        for tid in sorted(set(tids)):
            fence.guard_writer(db, tid)


def finish_with_transaction(db, writers):
    """Synchronous callers own commit. Keep admission until the outermost transaction ends."""
    bind_callbacks(db, writers)
    if "drama_pending_release" not in db.info:
        db.info["drama_pending_release"] = []

        @event.listens_for(db, "after_transaction_end")
        def release(session, transaction):
            if transaction.parent is None:
                pending = session.info["drama_pending_release"]
                while pending:
                    pending.pop().close()
    db.info["drama_pending_release"].append(writers)


def affected_tasks(db, account_id, account_name, paths, fids=(), works=()):
    from app.services.drama_slot_v2_retire import _discover

    paths = {posixpath.normpath("/" + str(p).strip("/")) for p in paths if p}
    ids = {str(fid) for fid in fids if fid}
    matched = set()
    if account_id and ids:
        matched.update(_discover(db, account_id, ids, [], {})[0])
    if account_id and paths and "/" not in paths:
        matched.update(_discover(db, account_id, set(), sorted(paths), {})[0])
    works = set(works) - {None}
    stmt = select(Task.id, Task.task_uid, Task.tmdb_id, Task.savepath).where(
        Task.task_type == "drama", or_(Task.id.in_(matched), Task.tmdb_id.in_(works),
                                     Task.account_name == account_name, Task.account_name.is_(None)))
    def overlaps(root):
        root = posixpath.normpath("/" + (root or "").strip("/"))
        return not paths or any(posixpath.commonpath([root, path]) in (root, path) for path in paths)

    return [(tid, uid) for tid, uid, work, root in db.execute(stmt)
            if tid in matched or work in works or overlaps(root)]


def admit_organize(db, account_id, name, paths, items):
    identities = affected_tasks(db, account_id, name, paths, (getattr(i, "fid", None) for i in items),
                                (getattr(i, "tmdb_id", None) for i in items))
    db.commit()  # Worker owns the completed planning stage. Never wait for admission under a write lock.
    _current.get().admit(db.get_bind(), identities, "organize")


def admit_delete(ctx, targets, db=None):
    """The detached path owns a batch scope. The legacy path ends with the caller transaction."""
    with Session(ctx["writer_bind"]) as reader:
        identities = affected_tasks(reader, ctx["account_id"], ctx["account_name"],
                                    (t.get("path") for t in targets), (t.get("fid") for t in targets))
    if not identities:
        return
    writers = _current.get()
    if writers is not None:
        writers.admit(ctx["writer_bind"], identities, "delete")
        return
    owned = Writers()
    try:
        owned.admit(ctx["writer_bind"], identities, "delete")
        if db is not None:
            finish_with_transaction(db, owned)
        else:
            ctx["pending_writers"] = owned
    except BaseException:
        owned.close()
        raise


def guard_task_edit(db, task, *, changes=None, deleting=False):
    if task.task_type == "drama":
        guard_callbacks(db, [task.id])
        changes = changes or {}
        changes_binding = (changes.get("account_name", task.account_name) != task.account_name
                           or changes.get("savepath") is not None and changes["savepath"] != task.savepath
                           or changes.get("task_type", task.task_type) != task.task_type)
        if fence.writer_deadlines(db, task.id, include_reconcile=deleting or changes_binding):
            fence.reject("CUTOVER_LOCKED", 423)
