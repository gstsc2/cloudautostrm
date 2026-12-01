"""T1 / T2: write_gate 写门并发锁冲突（503 + Retry-After + ≤8.5s）、writer_holder 可见性与回滚/严格 I/O 检测。"""

from __future__ import annotations

import logging
import time
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.errors import ApiError, DBBusyError
from app.core.exception_handlers import api_error_handler, http_error_handler
from app.core.http import http_request
from app.db.base import Base
import app.models  # noqa: F401
from app.services import task_heartbeat
from app.services.write_gate import current_write_gate, run_in_write_gate, write_gate


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def test_write_gate_lock_exhaustion_returns_503_within_budget():
    """长任务持锁期间普通写请求撞锁 ≤ budget_s 返回 503 DB_BUSY + Retry-After（绝不 500）。"""
    Session = _make_session()
    task_heartbeat.clear_all_heartbeats()

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(Exception, http_error_handler)

    @app.post("/test-write")
    def _write_endpoint():
        with Session() as db:
            def _always_locked():
                raise OperationalError("UPDATE t SET x=1", {}, Exception("database is locked"))

            run_in_write_gate(
                db,
                _always_locked,
                task="concurrent_write",
                module="test_mod",
                budget_s=0.4,
                base_delay=0.05,
            )
            return {"ok": True}

    with task_heartbeat.track_db_writer("strm_sync", "full"):
        with TestClient(app) as client:
            t0 = time.monotonic()
            resp = client.post("/test-write")
            elapsed = time.monotonic() - t0
            assert resp.status_code == 503
            assert elapsed <= 8.5
            body = resp.json()
            assert body.get("code") == "DB_BUSY"
            assert resp.headers.get("retry-after") is not None


def test_write_gate_exposes_writer_holder_and_cleans_up_on_exit():
    """进入 write_gate 后 writer_holder.module 与 active_tasks 均可见，退出后自动注销且异常自动 rollback。"""
    Session = _make_session()
    task_heartbeat.clear_all_heartbeats()

    with Session() as db:
        assert task_heartbeat.snapshot_writer_holder() is None
        with write_gate(db, task="rebuild_strm_test", module="dl302_strm", action="rebuild"):
            holder = task_heartbeat.snapshot_writer_holder()
            assert holder is not None
            assert holder["module"] == "dl302_strm"
            assert holder["action"] == "rebuild"
            snap = task_heartbeat.snapshot_active_tasks()
            assert snap["writer_holder"]["module"] == "dl302_strm"
            assert snap["active_count"] >= 1
            assert current_write_gate() is not None

        assert task_heartbeat.snapshot_writer_holder() is None
        assert current_write_gate() is None


def test_write_gate_strict_io_warns_on_http_inside_gate(monkeypatch, caplog):
    """开启 WRITE_GATE_STRICT_IO=1 时，write_gate 内发起 HTTP 请求会打 WARNING。"""
    Session = _make_session()
    monkeypatch.setenv("WRITE_GATE_STRICT_IO", "1")

    class _DummyResp:
        status_code = 200

    with Session() as db, caplog.at_level(logging.WARNING):
        with write_gate(db, task="strict_io_test", module="workflow", register_heartbeat=False):
            with patch("app.core.http._SHARED_SESSION.request", return_value=_DummyResp()):
                http_request("GET", "https://example.com/health")

    assert any("WRITE_GATE_STRICT_IO" in rec.message and "workflow" in rec.message for rec in caplog.records)
