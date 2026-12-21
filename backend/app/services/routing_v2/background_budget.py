"""Fixed low-priority operation budgets, independent from playback tokens."""
from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time


class BudgetBusy(RuntimeError):
    pass


class Lane:
    def __init__(self, qps):
        self.lock = threading.Lock()
        self.qps = qps
        self.reset()

    def reset(self):
        with self.lock:
            self.active = self.started = self.deferred = 0
            self.next_start = 0.0

    def status(self):
        with self.lock:
            return dict(active=self.active, started=self.started, deferred=self.deferred,
                        qps=self.qps, concurrency=1)


lanes = {"probe": Lane(1), "prewarm": Lane(1)}
_current = ContextVar("background_lane", default=None)


@contextmanager
def background_slot(kind, *, timeout=5.0):
    from app.services.quota_scheduler import is_scheduler_paused
    from app.extensions.runtime.drive_op import drive_op_priority, PRIORITY_BACKGROUND

    if _current.get() == kind:
        yield
        return
    lane = lanes[kind]
    end = time.monotonic() + timeout
    while True:
        if is_scheduler_paused():
            raise BudgetBusy("scheduler_paused")
        with lane.lock:
            now = time.monotonic()
            if not lane.active and now >= lane.next_start:
                lane.active = 1
                lane.started += 1
                lane.next_start = now + 1 / lane.qps
                break
            if now >= end:
                lane.deferred += 1
                raise BudgetBusy("background_busy")
        time.sleep(min(0.05, end - now))
    token = _current.set(kind)
    try:
        with drive_op_priority(PRIORITY_BACKGROUND):
            yield
    finally:
        _current.reset(token)
        with lane.lock:
            lane.active = 0
