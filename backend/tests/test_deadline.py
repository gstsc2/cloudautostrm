"""T3: run_with_deadline 可中断预算 + 结构化 progress 对象回归测试。"""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.deadline import run_with_deadline
from app.db.base import Base
import app.models  # noqa: F401
from app.services import drama_share_autoupdate, operation_logs, task_heartbeat


def test_run_with_deadline_interrupts_infinite_loop_within_1s():
    """死循环/长阻塞函数超过 deadline 必须在 1s 内返回 (None, 'deadline_exceeded')。"""
    stop_flag = threading.Event()
    timed_out = {"called": False}

    def _infinite_loop():
        while not stop_flag.is_set():
            time.sleep(0.05)
        return "never"

    t0 = time.monotonic()
    res, err = run_with_deadline(
        _infinite_loop,
        deadline_mono=t0 + 0.35,
        on_timeout=lambda: timed_out.__setitem__("called", True),
    )
    elapsed = time.monotonic() - t0
    stop_flag.set()

    assert res is None
    assert err == "deadline_exceeded"
    assert timed_out["called"] is True
    assert elapsed < 1.0, f"预期 <1.0s 返回，实际 {elapsed:.2f}s"


def test_run_with_deadline_fast_function_and_expired_deadline():
    res, err = run_with_deadline(lambda: 42, deadline_mono=time.monotonic() + 2.0)
    assert res == 42
    assert err is None

    res2, err2 = run_with_deadline(lambda: 99, deadline_mono=time.monotonic() - 0.1)
    assert res2 is None
    assert err2 == "deadline_exceeded"


def test_structured_progress_in_running_operations_and_budget_interrupt():
    """T3: /api/operation-logs/running 的 progress 为对象且 done/total 递增；单次慢 fetch 超预算立即中断。"""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    task_heartbeat.clear_all_heartbeats()

    stop_slow = threading.Event()

    def _slow_fetch(_db, *, keyword: str, deep: int = 0, drive_type=None):
        stop_slow.wait(timeout=5.0)
        return ([], False, None)

    with Session() as db, patch.object(drama_share_autoupdate, "fetch_task_suggestions", side_effect=_slow_fetch):
        with task_heartbeat.start_task(
            "t3_test_search",
            kind="drama_auto_search",
            module="drama_auto_search",
            action="manual_search",
            name="T3 结构化进度测试",
            stage="search",
            progress="准备中",
        ) as hb:
            hb.beat("search:后会友期", progress="1/2 关键词", done=1, total=2)
            running = operation_logs.list_running_operations(db)
            hit = next(x for x in running["items"] if x["id"] == "t3_test_search")
            assert isinstance(hit["progress"], dict)
            assert hit["progress"]["done"] == 1
            assert hit["progress"]["total"] == 2
            assert hit["progress"]["stage"] == "search:后会友期"
            assert hit["progress_text"] == "1/2 关键词"

            t0 = time.monotonic()
            filtered, _chg, stats = drama_share_autoupdate._search_candidates(
                db,
                names=["后会友期"],
                allowed_drives={"quark"},
                on_progress=lambda stage, progress=None, done=None, total=None: hb.beat(
                    stage, progress=progress, done=done, total=total
                ),
                deadline_mono=t0 + 0.35,
            )
            elapsed = time.monotonic() - t0
            stop_slow.set()
            assert elapsed < 1.5, f"单次慢 fetch 未被可中断预算截断，耗时 {elapsed:.2f}s"
            assert stats["budget_exhausted"] is True
            assert filtered == []

    engine.dispose()
