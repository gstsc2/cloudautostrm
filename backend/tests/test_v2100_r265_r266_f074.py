"""v2.10.0 定向回归测试：R2-65（写锁拆事务与 503 DB_BUSY）+ R2-66（请求 start/slow 日志、工作流步骤超时与心跳）+ F-074（异常日志已读水位）。"""

from __future__ import annotations

import logging
import time
import uuid

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.exc import OperationalError

from app.core.exception_handlers import http_error_handler
from app.core.security import create_access_token
from app.core.settings import settings
from app.db.drivers.sqlite import SQLiteDriver
from app.db.session import SessionLocal
from app.main import app
from app.models.operation_log import OperationLog
from app.models.ui_ack_state import UiAckState
from app.models.user import User
from app.models.workflow import Workflow
from app.services import dl302_strm, operation_logs, task_heartbeat, ui_ack
from app.services.workflows import engine as wf_engine
from app.services.workflows import modules as wf_modules


def _admin_headers() -> dict[str, str]:
    from app.core.deps import load_user_roles_permissions
    from app.core.security import hash_password
    from app.models.role import Role
    from app.services.setup import ensure_permissions_and_roles

    with SessionLocal() as db:
        ensure_permissions_and_roles(db)
        user = db.query(User).filter(User.username == "admin").first()
        if user is None:
            user = User(
                username="admin",
                email="admin@pytest.local",
                hashed_password=hash_password("AdminPass123!"),
                is_active=True,
            )
            db.add(user)
            db.flush()
            admin_role = db.query(Role).filter(Role.name == "admin").first()
            if admin_role is not None:
                user.roles.append(admin_role)
            db.commit()
        _roles, perms = load_user_roles_permissions(db, user.id)
        token = create_access_token(subject=str(user.id), permissions=perms)
        return {"Authorization": f"Bearer {token}"}


def test_r2_65_db_lock_returns_503_and_fast_sqlite_timeout() -> None:
    """R2-65: SQLite 锁超时默认降至 8s；全局异常处理器遇写锁返回 503 DB_BUSY 而非 500。"""
    drv = SQLiteDriver(settings)
    assert float(drv.connect_args()["timeout"]) == 8.0

    lock_exc = OperationalError("INSERT INTO audit_logs ...", {}, Exception("database is locked"))
    resp = http_error_handler(None, lock_exc)  # type: ignore[arg-type]
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "3"
    assert b"DB_BUSY" in resp.body
    assert "系统正在整理/刷新，请稍后重试".encode("utf-8") in resp.body


def test_r2_65_auto_strm_rebuild_mutex_skips_overlap(db_session, monkeypatch) -> None:
    """R2-65: maybe_auto_generate_dl302_strm 单实例互斥，并发重入时安全跳过不叠加写锁。"""
    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda db, mode=None: {"strm_enabled": True, "strm_prefix_url": "http://127.0.0.1:5116"},
    )
    assert dl302_strm._auto_strm_rebuild_lock.acquire(blocking=False)
    try:
        res = dl302_strm.maybe_auto_generate_dl302_strm(db_session, source="test.overlap")
        assert res is None
    finally:
        dl302_strm._auto_strm_rebuild_lock.release()


def test_r2_66_workflow_step_timeout_and_heartbeat_overview(db_session, monkeypatch) -> None:
    """R2-66: 工作流步骤超时自动熔断记 failed + operation_logs(action='timeout')；overview 暴露活跃/最久未心跳任务。"""
    task_heartbeat.clear_all_heartbeats()

    def _hung_handler(step_db, cfg, ctx):
        time.sleep(2.0)
        return {"ok": True}

    monkeypatch.setitem(wf_modules.MODULE_HANDLERS, "_test_hang", _hung_handler)
    wf = Workflow(
        uid=uuid.uuid4().hex,
        name="超时自愈测试工作流",
        enabled=True,
        trigger_type="manual",
        on_failure="stop",
        steps_json='[{"module":"_test_hang","name":"慢步骤","enabled":true,"config":{"timeout_seconds":0.2}}]',
    )
    db_session.add(wf)
    db_session.commit()

    t0 = time.monotonic()
    run = wf_engine.run_workflow(db_session, wf, trigger_source="manual")
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5, f"超时熔断未及时返回: {elapsed:.2f}s"
    assert run.status == "failed"

    timeout_log = (
        db_session.query(OperationLog)
        .filter(OperationLog.module == "workflow", OperationLog.action == "timeout", OperationLog.status == "failed")
        .order_by(OperationLog.id.desc())
        .first()
    )
    assert timeout_log is not None
    assert "超时" in str(timeout_log.summary or "")

    # 心跳注册与 overview 暴露
    headers = _admin_headers()
    client = TestClient(app)
    with task_heartbeat.start_task("wf:99", kind="workflow_step", name="测试长任务", stage="refresh_cache", timeout_seconds=120):
        r = client.get("/api/system/overview?refresh=true", headers=headers)
        assert r.status_code == 200, r.text
        q = r.json()["queue"]
        assert q["longest_unbeaten_task"] is not None
        assert q["longest_unbeaten_task"]["task_id"] == "wf:99"
        assert q["longest_unbeaten_task"]["name"] == "测试长任务"


def test_r2_66_timing_middleware_logs_start() -> None:
    """R2-66: /api/ 请求进入时立即输出 start 访问日志，避免挂死请求无痕。"""
    records: list[str] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    access_logger = logging.getLogger("app.access")
    h = _CaptureHandler()
    access_logger.addHandler(h)
    try:
        headers = _admin_headers()
        client = TestClient(app)
        r = client.get("/api/operation-logs/ack-state", headers=headers)
        assert r.status_code == 200
    finally:
        access_logger.removeHandler(h)
    assert any("start method=GET path=/api/operation-logs/ack-state" in msg for msg in records), records


def test_f074_operation_logs_ack_watermark_and_single_alembic_head() -> None:
    """F-074: 完整覆盖 6 条验收项（新增计数、已读清零、幂等不倒退、再失败只计新增、旧日志清理后不误报、单 head 迁移）。"""
    # 1. 校验 Alembic 单一 head
    cfg = Config("alembic.ini")
    cfg.set_main_option("script_location", "alembic")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f"unexpected alembic heads: {heads}"

    headers = _admin_headers()
    client = TestClient(app)
    created_ids: list[int] = []

    with SessionLocal() as db:
        # 清理旧 ack 水位以便隔离测试（结束时还原）
        old_row = db.query(UiAckState).filter(UiAckState.key == ui_ack.ACK_OPLOGS_FAILED).first()
        old_until = int(old_row.until_id) if old_row else None
        if old_row is not None:
            db.delete(old_row)
            db.commit()

        # 确保基线清零：先 ack 掉已有历史失败
        cur_max = ui_ack.max_failed_log_id(db)
        if cur_max > 0:
            ui_ack.ack_until(db, until_id=cur_max)
            db.commit()

        id_f1 = operation_logs.write_operation_log(
            db, module="notify", action="test_f074", status="failed", trigger="manual", summary="F-074 失败1"
        )
        id_f2 = operation_logs.write_operation_log(
            db, module="notify", action="test_f074", status="failed", trigger="manual", summary="F-074 失败2"
        )
        id_skip = operation_logs.write_operation_log(
            db, module="notify", action="test_f074", status="skipped", trigger="manual", summary="F-074 跳过"
        )
        db.commit()
        assert isinstance(id_f1, int) and isinstance(id_f2, int) and isinstance(id_skip, int)
        created_ids.extend([id_f1, id_f2, id_skip])

    try:
        # 验收 1：2 条新失败，skipped 不计入 failed_new
        s1 = client.get("/api/operation-logs/summary?hours=24", headers=headers).json()
        assert s1["failed_new"] == 2
        ov1 = client.get("/api/system/overview?hours=24&refresh=true", headers=headers).json()
        assert ov1["oplogs"]["failed_new"] == 2
        assert ov1["oplogs"]["failed"] >= 2

        # 验收 2 & 3：调用 ack（省略 until_id）只推进到最大 failed id（id_f2，不是 id_skip），清零 failed_new
        a1 = client.post("/api/operation-logs/ack", headers=headers, json={})
        assert a1.status_code == 200, a1.text
        assert a1.json()["ok"] is True
        assert a1.json()["until_id"] == id_f2

        s2 = client.get("/api/operation-logs/summary?hours=24", headers=headers).json()
        assert s2["failed_new"] == 0
        assert s2["acked_until_id"] == id_f2
        ov2 = client.get("/api/system/overview?hours=24", headers=headers).json()
        assert ov2["oplogs"]["failed_new"] == 0

        # 验收 5：重复 ack / 传更小 until_id 幂等且不倒退
        for body in ({}, {"until_id": 1}, {"until_id": id_f1}):
            ar = client.post("/api/operation-logs/ack", headers=headers, json=body)
            assert ar.status_code == 200
            assert ar.json()["until_id"] == id_f2

        st = client.get("/api/operation-logs/ack-state", headers=headers)
        assert st.status_code == 200
        assert st.json()["until_id"] == id_f2

        # 验收 4：再制造 1 条新失败 → failed_new == 1
        with SessionLocal() as db:
            id_f3 = operation_logs.write_operation_log(
                db, module="notify", action="test_f074", status="failed", trigger="manual", summary="F-074 新失败3"
            )
            db.commit()
            assert isinstance(id_f3, int)
            created_ids.append(id_f3)

        ov3 = client.get("/api/system/overview?hours=24&refresh=true", headers=headers).json()
        assert ov3["oplogs"]["failed_new"] == 1

        # 验收 6：ack 后即使删除旧日志行，依然不会误报
        a2 = client.post("/api/operation-logs/ack", headers=headers, json={})
        assert a2.status_code == 200 and a2.json()["until_id"] == id_f3
        with SessionLocal() as db:
            db.execute(delete(OperationLog).where(OperationLog.id.in_(created_ids)))
            db.commit()
        created_ids.clear()

        ov4 = client.get("/api/system/overview?hours=24&refresh=true", headers=headers).json()
        assert ov4["oplogs"]["failed_new"] == 0
    finally:
        with SessionLocal() as db:
            if created_ids:
                db.execute(delete(OperationLog).where(OperationLog.id.in_(created_ids)))
            row = db.query(UiAckState).filter(UiAckState.key == ui_ack.ACK_OPLOGS_FAILED).first()
            if old_until is None:
                if row is not None:
                    db.delete(row)
            else:
                if row is not None:
                    row.until_id = old_until
            db.commit()
