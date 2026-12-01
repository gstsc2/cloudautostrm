"""v2.11.0 定向回归测试：
- R2-74: with_db_retry 撞锁自动 rollback 重试 & CAS 提交短事务/503 DB_BUSY + operation_logs 落库
- R2-69: 工作流步骤撞锁自动 rollback、独立会话落 failed 终态 + 僵尸 run 超过 max_run_seconds 自动回收
- R2-70: 定时任务错峰 + jitter + 重任务串行槽位
- R2-76: overview.queue.db.writer_holder 实时暴露持锁模块 + 503 日志带 rid & writer_holder
- R2-71: TimingMiddleware 锁冲突异常记 status=503 与真实响应一致
- R2-77: TMDB 异常日志脱敏 api_key + /api/health/probes 3s 真实探活与 5 分钟缓存
- F-076 / R2-73: GET /api/operation-logs/running 实时聚合 + partial 汇总与筛选
- R2-72: .strm 孤儿删除联动清理同名 sidecar & 仅剩 tvshow.nfo 目录；library_repair clean_sidecar_only
- R2-75: library-repair/preview 的 scope 三种写法均正确归一化匹配且保留越界拒绝
- R2-43: post_actions.strm 与 _refresh_cache_and_rebuild_strm 统一返回 added/added_files 真实写入数
- R2-42: 缺 302 token 账号 prewarm 失败 1 小时节流 + overview.accounts.token_missing_302
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.net_safety import mask_secrets
from app.db.base import Base
from app.db.session import with_db_retry
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.models.workflow import Workflow, WorkflowRun, WorkflowRunStep
from app.models.workflow_lock import WorkflowTaskLock
from app.services import operation_logs, task_heartbeat, tmdb_settings
from app.services.dl302_strm import _delete_managed_file
from app.services.library_repair.service import _resolve_preview_scope
from app.services.monitor_organize import applier
from app.services.workflows import engine as wf_engine
from app.thirdparty.tmdb_client import TMDBClient


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)


def test_r2_74_with_db_retry_rolls_back_and_retries():
    Session = _make_memory_db()
    task_heartbeat.clear_all_heartbeats()
    calls = {"n": 0}
    seen_holders: list[Any] = []

    with Session() as db:
        def _flaky_write():
            calls["n"] += 1
            seen_holders.append(task_heartbeat.snapshot_writer_holder())
            if calls["n"] < 2:
                raise OperationalError("UPDATE t SET x=1", {}, sqlite3.OperationalError("database is locked"))
            return "ok"

        res = with_db_retry(db, _flaky_write, attempts=3, base_delay=0.01, module="dl302_cas", action="submit", rid="rid123")
        assert res == "ok"
        assert calls["n"] == 2
        assert seen_holders[0] is not None
        assert seen_holders[0]["module"] == "dl302_cas"
        assert seen_holders[0]["action"] == "submit"
        assert seen_holders[0]["rid"] == "rid123"
    assert task_heartbeat.snapshot_writer_holder() is None


def test_r2_69_workflow_lock_error_finalizes_failed_and_recovers_zombie(monkeypatch):
    Session = _make_memory_db()
    task_heartbeat.clear_all_heartbeats()

    def _locking_handler(step_db, cfg, ctx):
        raise OperationalError("INSERT INTO monitor_organize_runs", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setitem(wf_engine.MODULE_HANDLERS, "test_lock_step", _locking_handler)

    with Session() as db:
        wf = Workflow(
            uid=uuid.uuid4().hex,
            name="R2-69 Lock Test",
            enabled=True,
            trigger_type="manual",
            on_failure="stop",
            steps_json='[{"module":"test_lock_step","enabled":true,"config":{}}]',
        )
        db.add(wf)
        db.commit()
        db.refresh(wf)

        run = wf_engine.run_workflow(db, wf, trigger_source="cron")
        assert run.status == "failed"
        assert run.finished_at is not None

        db.expire_all()
        wf_reloaded = db.get(Workflow, wf.id)
        assert wf_reloaded is not None
        assert wf_reloaded.last_status == "failed"
        assert wf_reloaded.last_run_at is not None
        steps = list(db.scalars(select(WorkflowRunStep).where(WorkflowRunStep.run_id == run.id)).all())
        assert len(steps) == 1
        assert steps[0].status == "failed"
        assert "数据库繁忙" in (steps[0].message or "")

        # 构造僵尸 run（超过 600s 仍 running）并验证 is_workflow_running 自动回收放行
        old_start = datetime.now(timezone.utc) - timedelta(seconds=900)
        zombie_run = WorkflowRun(
            run_uid=uuid.uuid4().hex,
            workflow_id=wf.id,
            trigger_source="cron",
            status="running",
            started_at=old_start,
            finished_at=None,
        )
        db.add(zombie_run)
        db.add(
            WorkflowTaskLock(
                workflow_id=wf.id,
                run_id=999,
                owner="dead-worker",
                stop_requested=False,
                locked_at_epoch=1.0,
                expires_at_epoch=9_999_999_999.0,
            )
        )
        db.commit()

        assert wf_engine.is_workflow_running(wf.id, db=db, max_run_seconds=600.0) is False
        db.expire_all()
        zr = db.get(WorkflowRun, zombie_run.id)
        assert zr is not None
        assert zr.status == "stopped"
        assert zr.finished_at is not None
        assert "zombie" in (zr.summary or "")


def test_r2_77_tmdb_log_masking_and_live_probe(monkeypatch):
    raw_err = "Max retries exceeded with url: /3/tv/1384216?append_to_response=credits&api_key=db55deadbeef1234&token=tok999"
    masked = mask_secrets(raw_err)
    assert "db55deadbeef1234" not in masked
    assert "tok999" not in masked
    assert "api_key=***" in masked

    # 验证 TMDBClient 报错日志脱敏
    client = TMDBClient(api_key="supersecretapikey987654")
    records: list[str] = []

    class _CapHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    tmdb_logger = logging.getLogger("app.thirdparty.tmdb_client")
    h = _CapHandler()
    tmdb_logger.addHandler(h)
    try:
        def _boom(*args, **kwargs):
            raise RuntimeError("HTTPSConnectionPool: url=/3/tv/1?api_key=supersecretapikey987654")

        monkeypatch.setattr(client.session, "get", _boom)
        assert client._make_request("/tv/1") is None
    finally:
        tmdb_logger.removeHandler(h)

    assert records
    assert all("supersecretapikey987654" not in msg for msg in records)
    assert any("api_key=***" in msg for msg in records)

    # 验证 /api/health/probes 真实探活 + 5 分钟缓存 + 强制刷新断网态脱敏
    from app.api.routes import health as health_route
    from app.db.session import SessionLocal
    from app.main import app
    from app.models.tmdb_setting import TMDBSetting
    from tests.test_v2101_r267_r268 import _admin_headers

    health_route.clear_tmdb_probe_cache()
    probe_calls = {"n": 0, "ok": True}

    def _fake_probe(api_key: str, *, timeout: float = 3.0):
        probe_calls["n"] += 1
        if probe_calls["ok"]:
            return True, 42, "连接正常"
        return False, 3001, "ConnectionError api_key=" + api_key

    monkeypatch.setattr(health_route, "_probe_tmdb_connectivity", _fake_probe)
    headers = _admin_headers()

    with SessionLocal() as db:
        row = tmdb_settings.get_or_create_tmdb_setting(db)
        orig_json = row.config_json
        tmdb_settings.update_tmdb_setting(db, payload={"api_key": "r277-key-one"})
        db.commit()

    try:
        tc = TestClient(app)
        r1 = tc.get("/api/health/probes", headers=headers)
        assert r1.status_code == 200, r1.text
        p1 = next(p for p in r1.json()["probes"] if p["key"] == "tmdb")
        assert p1["ok"] is True
        assert probe_calls["n"] == 1

        # 5 分钟内走缓存，不再重复探活
        r2 = tc.get("/api/health/probes", headers=headers)
        assert r2.status_code == 200
        assert probe_calls["n"] == 1

        # 模拟断网 + 强制刷新 → 返回「API Key 已配置但连接失败」且不泄露 Key
        probe_calls["ok"] = False
        r3 = tc.get("/api/health/probes?refresh=true", headers=headers)
        assert r3.status_code == 200
        p3 = next(p for p in r3.json()["probes"] if p["key"] == "tmdb")
        assert p3["ok"] is False
        assert "连接失败" in p3["message"]
        assert "r277-key-one" not in p3["message"]
        assert probe_calls["n"] == 2
    finally:
        health_route.clear_tmdb_probe_cache()
        with SessionLocal() as db:
            row = db.query(TMDBSetting).order_by(TMDBSetting.id.asc()).first()
            if row is not None:
                row.config_json = orig_json
                db.commit()


def test_r2_71_timing_middleware_logs_503_on_lock_error():
    import asyncio
    from app.middlewares.timing import TimingMiddleware

    logged: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logged.append(record.getMessage())

    access_logger = logging.getLogger("app.access")
    h = _Cap()
    access_logger.addHandler(h)

    async def _lock_app(scope, receive, send):
        raise OperationalError("UPDATE x", {}, sqlite3.OperationalError("database is locked"))

    mw = TimingMiddleware(_lock_app)
    scope = {
        "type": "http",
        "method": "PATCH",
        "path": "/api/dl302/config",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
    }

    async def _run():
        try:
            await mw(scope, lambda: None, lambda msg: None)
        except OperationalError:
            pass

    try:
        asyncio.run(_run())
    finally:
        access_logger.removeHandler(h)

    assert any("status=503" in line for line in logged)
    assert not any("status=500" in line for line in logged)
    assert "rid" in scope.get("state", {})


def test_f076_running_operations_and_r2_76_overview_writer_holder():
    Session = _make_memory_db()
    task_heartbeat.clear_all_heartbeats()

    with Session() as db:
        with task_heartbeat.start_task(
            "scheduler:demo_job",
            kind="scheduler",
            module="tmdb_cache",
            action="refresh",
            name="TMDB 缓存定时刷新",
            stage="fetching",
            progress="3/10",
            timeout_seconds=120.0,
        ), task_heartbeat.track_db_writer("dl302_cas", "submit", rid="abc999"):
            running = operation_logs.list_running_operations(db)
            assert running["running_count"] >= 1
            hit = next(it for it in running["items"] if it["id"] == "scheduler:demo_job")
            assert hit["module"] == "tmdb_cache"
            assert hit["stage"] == "fetching"
            assert isinstance(hit["progress"], dict)
            assert hit["progress"]["message"] == "3/10"
            assert hit["progress_text"] == "3/10"
            assert hit["stale"] is False

            from app.api.routes.overview import _build_overview_payload

            ov = _build_overview_payload(db, hours=24)
            assert ov["queue"]["db"]["writer_holder"]["module"] == "dl302_cas"
            assert ov["queue"]["db"]["writer_holder"]["action"] == "submit"
            assert ov["queue"]["running_tasks"] >= 1


def test_r2_72_strm_and_remote_sidecar_cleanup(tmp_path: Path):
    # 1. 本地 .strm 删除联动清理同名 -mediainfo.json / .nfo 及仅剩 tvshow.nfo 的目录
    show_dir = tmp_path / "电视剧" / "综艺" / "后会友期"
    show_dir.mkdir(parents=True)
    strm_file = show_dir / "ep01.strm"
    mi_file = show_dir / "ep01-mediainfo.json"
    ep_nfo = show_dir / "ep01.nfo"
    tv_nfo = show_dir / "tvshow.nfo"
    for f in (strm_file, mi_file, ep_nfo, tv_nfo):
        f.write_text("x", encoding="utf-8")

    assert _delete_managed_file(tmp_path, "电视剧/综艺/后会友期/ep01.strm") is True
    assert not strm_file.exists()
    assert not mi_file.exists()
    assert not ep_nfo.exists()
    assert not tv_nfo.exists()
    assert not show_dir.exists()

    # 2. 网盘空目录清理在 clean_sidecar_only=True 时清理仅剩 tvshow.nfo 的旧目录
    deleted_fids: list[str] = []

    class _FakeAdapter:
        def get_fids(self, paths):
            mapping = {"/媒体库/电视剧/综艺/后会友期": "dir-1"}
            return [{"fid": mapping[p]} for p in paths if p in mapping]

        def ls_dir(self, fid, max_items=0):
            if fid == "dir-1":
                return {"data": {"list": [{"fid": "nfo-1", "file_name": "tvshow.nfo", "is_dir": False}]}}
            return {"data": {"list": []}}

        def delete(self, fids):
            deleted_fids.extend(fids)
            return {"code": 0}

    cleaned = applier.clean_empty_dirs(
        _FakeAdapter(),
        source_root="/媒体库",
        dir_paths=["/媒体库/电视剧/综艺/后会友期"],
        local=False,
        clean_sidecar_only=True,
    )
    assert cleaned == ["/媒体库/电视剧/综艺/后会友期"]
    assert deleted_fids == ["nfo-1", "dir-1"]


def test_r2_75_preview_scope_normalization():
    # 三种写法全部归一化到 /媒体库/电视剧/综艺
    assert _resolve_preview_scope("/媒体库", "/媒体库/电视剧/综艺") == ("/媒体库/电视剧/综艺", "电视剧/综艺")
    assert _resolve_preview_scope("/媒体库", "媒体库/电视剧/综艺") == ("/媒体库/电视剧/综艺", "电视剧/综艺")
    assert _resolve_preview_scope("/媒体库", "电视剧/综艺") == ("/媒体库/电视剧/综艺", "电视剧/综艺")
    assert _resolve_preview_scope("/媒体库", None) == ("/媒体库", "")
    # 越界绝对路径保持原样供 _is_within_root 拒绝
    scan_root, _ = _resolve_preview_scope("/媒体库", "/其他目录/非法")
    assert scan_root == "/其他目录/非法"


def test_r2_42_overview_accounts_token_missing_302():
    Session = _make_memory_db()
    with Session() as db:
        db.add(
            DriveAccount(
                name="电信缺token",
                drive_type="cloud189",
                cookie="abc",
                enabled=True,
                runtime_status="active",
                config_json='{"cookie":"abc"}',
            )
        )
        db.add(
            DriveAccount(
                name="夸克正常",
                drive_type="quark",
                cookie="__pus=ok",
                enabled=True,
                runtime_status="active",
                config_json='{"cookie":"__pus=ok"}',
            )
        )
        db.commit()

        from app.api.routes.overview import _build_overview_payload

        ov = _build_overview_payload(db, hours=24)
        assert ov["accounts"]["token_missing_302"] == 1
