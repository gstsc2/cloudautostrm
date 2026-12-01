"""v2.24.0 验收测试：
- R2-144 (P2): 启动恢复扫描与工作流抢锁 —— 等待上限动态对齐 600s（支持 WORKFLOW_LSDIR_WAIT_MAX_SECONDS 覆盖），
  超时降级 partial（带 pending_dirs 与中文文案），不掐断后续 STRM 步骤，工作流整体仍 success
- R2-145 (P3): 监控源绑定不存在/已停用账号时明确区分报错（MONITOR_ACCOUNT_NOT_FOUND / DRIVE_ACCOUNT_INACTIVE）
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.deps import CurrentUser, get_current_user
from app.core.error_catalog import export_catalog
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.monitor_source import MonitorSource
from app.models.workflow import Workflow, WorkflowRun, WorkflowRunStep
from app.services import drive_account_lsdir_refresh_status as refresh_status
from app.services import drive_account_lsdir_scan as lsdir_scan
from app.services.workflows import engine as wf_engine
from app.services.workflows import modules as wf_modules


def _make_session(tmp_path: Path):
    db_path = tmp_path / "v2240.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal


def _fake_admin() -> CurrentUser:
    user = SimpleNamespace(id=1, username="admin", is_active=True, role="admin")
    return CurrentUser(user=user, roles=["admin"], permissions={TASK_READ, TASK_WRITE, TASK_RUN})


# ---------------------------------------------------------------- R2-144


def test_r2_144_lsdir_busy_error_has_chinese_context_and_pending_dirs():
    """R2-144: 扫描锁等待超时抛出 DriveAccountLsdirScanBusyError，含中文上下文与 pending_dirs。"""
    acc_id = 987654
    refresh_status.clear_status(acc_id)
    refresh_status.mark_running(acc_id, drive_type="quark", kind="targeted", source="startup.recover_static_lsdir", savepath="/媒体库")
    refresh_status.update_progress(acc_id, scanned_dirs=10, cached_items=40, current_path="/媒体库/剧集", pending_dirs=36)
    with lsdir_scan._running_accounts_lock:
        lsdir_scan._running_accounts.add(acc_id)
    try:
        try:
            lsdir_scan.refresh_drive_account_lsdir_paths(
                acc_id,
                savepath="/媒体库",
                relative_dir_paths=None,
                source="workflow.refresh_cache",
                wait_if_busy=True,
                max_wait_seconds=0.1,
            )
            assert False, "expected DriveAccountLsdirScanBusyError"
        except lsdir_scan.DriveAccountLsdirScanBusyError as exc:
            assert exc.account_id == acc_id
            assert exc.pending_dirs == 36
            assert "扫描进行中" in str(exc)
            assert "pending_dirs=36" in str(exc)
            assert "已等待=" in str(exc)
    finally:
        with lsdir_scan._running_accounts_lock:
            lsdir_scan._running_accounts.discard(acc_id)
        refresh_status.clear_status(acc_id)


def test_r2_144_refresh_cache_timeout_degrades_to_partial_and_workflow_continues(tmp_path: Path, monkeypatch):
    """R2-144: WORKFLOW_LSDIR_WAIT_MAX_SECONDS=0.1 时刷新步骤降级 partial，工作流继续执行第 3 步 STRM 且整体 success。"""
    _engine, SessionLocal = _make_session(tmp_path)
    db = SessionLocal()
    try:
        acc = DriveAccount(name="夸克测试", drive_type="quark", cookie="c=1", enabled=True, runtime_status="active")
        db.add(acc)
        db.flush()
        acc_id = int(acc.id)

        wf = Workflow(
            uid="wf-v2240-test",
            name="待整理→刷新→STRM",
            enabled=True,
            on_failure="stop",
            steps_json=json.dumps(
                [
                    {"module": "step_ok_1", "name": "整理入库", "enabled": True, "config": {}},
                    {"module": "refresh_cache", "name": "刷新 lsdir 缓存", "enabled": True, "config": {"account_ids": [acc_id]}},
                    {"module": "strm_sync", "name": "STRM 增量生成", "enabled": True, "config": {}},
                ],
                ensure_ascii=False,
            ),
        )
        db.add(wf)
        db.commit()

        refresh_status.clear_status(acc_id)
        refresh_status.mark_running(acc_id, drive_type="quark", kind="targeted", source="startup.recover_static_lsdir", savepath="/媒体库")
        refresh_status.update_progress(acc_id, scanned_dirs=12, cached_items=50, current_path="/媒体库", pending_dirs=28)
        monkeypatch.setenv("WORKFLOW_LSDIR_WAIT_MAX_SECONDS", "0.1")

        strm_called = {"count": 0}

        def _fake_step1(_step_db, _cfg, _ctx):
            return {"ok": True, "message": "整理完成 3 项"}

        def _fake_strm(_step_db, _cfg, _ctx):
            strm_called["count"] += 1
            return {"ok": True, "message": "STRM 增量同步完成 total=66"}

        patched_handlers = {
            **wf_engine.MODULE_HANDLERS,
            "step_ok_1": _fake_step1,
            "refresh_cache": wf_modules._run_refresh_cache,
            "strm_sync": _fake_strm,
        }

        with lsdir_scan._running_accounts_lock:
            lsdir_scan._running_accounts.add(acc_id)
        try:
            with patch.dict(wf_engine.MODULE_HANDLERS, patched_handlers, clear=True):
                run = wf_engine.run_workflow(db, wf, trigger_source="manual")
        finally:
            with lsdir_scan._running_accounts_lock:
                lsdir_scan._running_accounts.discard(acc_id)
            refresh_status.clear_status(acc_id)

        # 验证结果：整轮 success，第 2 步 partial 含 pending_dirs/扫描进行中，第 3 步 STRM 必须执行
        run_row = db.get(WorkflowRun, run.id)
        assert run_row is not None
        assert run_row.status == "success"
        assert "部分 1" in (run_row.summary or "")
        assert strm_called["count"] == 1

        steps = list(
            db.scalars(
                select(WorkflowRunStep).where(WorkflowRunStep.run_id == run.id).order_by(WorkflowRunStep.seq.asc())
            ).all()
        )
        assert len(steps) == 3
        assert steps[0].status == "success"
        assert steps[1].status == "partial"
        assert "扫描进行中" in (steps[1].message or "")
        assert f"account={acc_id}" in (steps[1].message or "")
        assert "pending_dirs=28" in (steps[1].message or "")
        assert "STRM 使用现有缓存" in (steps[1].message or "")
        assert steps[2].status == "success"
        assert "total=66" in (steps[2].message or "")
    finally:
        db.close()


def test_r2_144_default_wait_limit_aligned_to_600s_and_scales_with_pending_dirs(tmp_path: Path, monkeypatch):
    """R2-144: 默认等待上限对齐 600s（不再是 60s），且随 pending_dirs 动态计算并封顶 600s。"""
    monkeypatch.delenv("WORKFLOW_LSDIR_WAIT_MAX_SECONDS", raising=False)
    _engine, SessionLocal = _make_session(tmp_path)
    db = SessionLocal()
    try:
        acc = DriveAccount(name="夸克动态", drive_type="quark", cookie="c=1", enabled=True, runtime_status="active")
        db.add(acc)
        db.commit()
        acc_id = int(acc.id)

        captured_waits: list[float] = []

        def _fake_refresh(_acc_id, **kwargs):
            captured_waits.append(float(kwargs.get("max_wait_seconds") or 0.0))
            return lsdir_scan.ScanStats(scanned_dirs=5, cached_items=20)

        refresh_status.clear_status(acc_id)
        with patch("app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths", side_effect=_fake_refresh):
            res0 = wf_modules._run_refresh_cache(db, {"account_ids": [acc_id]}, {})
            assert res0["ok"] is True
            assert captured_waits[-1] == 600.0

            refresh_status.mark_running(acc_id, drive_type="quark", kind="targeted", source="startup.recover_static_lsdir", savepath="/媒体库")
            refresh_status.update_progress(acc_id, scanned_dirs=2, cached_items=8, current_path="/媒体库", pending_dirs=150)
            res1 = wf_modules._run_refresh_cache(db, {"account_ids": [acc_id]}, {})
            assert res1["ok"] is True
            assert captured_waits[-1] == 300.0
            assert "pending_dirs=150" in res1["message"]
            assert "扫描进行中" in res1["message"]
        refresh_status.clear_status(acc_id)
    finally:
        db.close()


# ---------------------------------------------------------------- R2-145


def test_r2_145_missing_and_disabled_account_distinct_errors(tmp_path: Path):
    """R2-145: 监控源账号不存在报 MONITOR_ACCOUNT_NOT_FOUND(retryable=False)；停用报账号已停用。"""
    cat = export_catalog()["items"]
    assert "MONITOR_ACCOUNT_NOT_FOUND" in cat
    assert cat["MONITOR_ACCOUNT_NOT_FOUND"]["retryable"] is False

    _engine, SessionLocal = _make_session(tmp_path)

    def _override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _fake_admin
    try:
        db = SessionLocal()
        src_missing = MonitorSource(name="不存在测试源", account_name="不存在的账号", dir_path="/待整理", enabled=True)
        db.add(src_missing)
        acc_disabled = DriveAccount(name="停用夸克", drive_type="quark", cookie="c=1", enabled=False, runtime_status="disabled")
        db.add(acc_disabled)
        src_disabled = MonitorSource(name="停用测试源", account_name="停用夸克", dir_path="/待整理", enabled=True)
        db.add(src_disabled)
        db.commit()
        missing_id = src_missing.id
        disabled_id = src_disabled.id
        db.close()

        client = TestClient(app)

        r_missing = client.post(f"/api/monitor-organize/sources/{missing_id}/scan")
        assert r_missing.status_code == 400
        body_m = r_missing.json()
        assert body_m.get("code") == "MONITOR_ACCOUNT_NOT_FOUND"
        assert "不存在" in (body_m.get("message") or "")
        assert "适配器登录失败" not in (body_m.get("message") or "")

        r_disabled = client.post(f"/api/monitor-organize/sources/{disabled_id}/scan")
        assert r_disabled.status_code == 400
        body_d = r_disabled.json()
        assert body_d.get("code") == "DRIVE_ACCOUNT_INACTIVE"
        assert "已停用" in (body_d.get("message") or "")
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
