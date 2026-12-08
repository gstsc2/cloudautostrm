"""v2.18.1 专项回归测试：R2-113 / R2-114 / R2-115 / R2-116 / R2-117。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.router import api_router
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.db.base import Base
from app.db.session import get_db
import app.models  # noqa: F401
from app.services.selfcheck import checks as sc_checks
from app.services.selfcheck import get_selfcheck_job, render_selfcheck_markdown, runner as sc_runner, start_selfcheck_job


def _make_client(db_session) -> TestClient:
    all_perms = {code for code, _desc in PERMISSIONS_SEED}
    fake_user = CurrentUser(
        user=SimpleNamespace(id=1, username="v2181_admin", is_active=True),
        roles=["admin"],
        permissions=all_perms,
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, http_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        yield db_session

    def _override_user():
        return fake_user

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


# ---------------------------------------------------------------------------
# R2-113: 自检三方对账（快速同步路径 + 缓存合并 + 报告 drive_scan_source）
# ---------------------------------------------------------------------------
def test_r2113_three_way_reconcile_sources(db_session, tmp_path, monkeypatch):
    from app.services import dl302_strm as _strm_svc

    empty_strm = tmp_path / "empty_strm_r2113"
    empty_strm.mkdir(parents=True, exist_ok=True)
    _orig_load = _strm_svc.load_effective_strm_config
    monkeypatch.setattr(
        _strm_svc,
        "load_effective_strm_config",
        lambda db, mode=None: {**_orig_load(db, mode=mode), "strm_root_dir": str(empty_strm)},
    )
    # 1. include_drive_scan=False -> not_requested，绝不触发实时列举
    r1 = sc_checks.check_data_three_way_reconcile(db_session, include_drive_scan=False)
    assert r1["status"] == "pass"
    assert r1["evidence"]["drive_scan_source"] == "not_requested"

    # 2. include_drive_scan=True 且无缓存 -> skipped_no_cache
    with patch("app.services.three_way_reconcile.get_latest_drive_scan_report", return_value=None):
        r2 = sc_checks.check_data_three_way_reconcile(db_session, include_drive_scan=True)
    assert r2["status"] == "pass"
    assert r2["evidence"]["drive_scan_source"] == "skipped_no_cache"
    assert "drive_scan_hint" in r2["evidence"]

    # 3. include_drive_scan=True 且有缓存 -> cached
    fake_cached = {"drive_scan": {"scanned_files": 12, "scanned_accounts": 1}}
    with patch("app.services.three_way_reconcile.get_latest_drive_scan_report", return_value=fake_cached):
        r3 = sc_checks.check_data_three_way_reconcile(db_session, include_drive_scan=True)
    assert r3["status"] == "pass"
    assert r3["evidence"]["drive_scan_source"] == "cached"


# ---------------------------------------------------------------------------
# R2-113 + R2-114: 端到端全量自检跑完（含全量 OpenAPI GET 冒烟）；v2.25.1 起新增 data.naming_conflicts → 10 项
# ---------------------------------------------------------------------------
def test_r2113_r2114_selfcheck_full_checks_completed(tmp_path, monkeypatch):
    from app.services import dl302_strm as _strm_svc

    empty_strm = tmp_path / "empty_strm_selfcheck"
    empty_strm.mkdir(parents=True, exist_ok=True)
    _orig_load = _strm_svc.load_effective_strm_config
    monkeypatch.setattr(
        _strm_svc,
        "load_effective_strm_config",
        lambda db, mode=None: {**_orig_load(db, mode=mode), "strm_root_dir": str(empty_strm)},
    )
    engine = create_engine(
        f"sqlite:///{tmp_path / 'selfcheck_v2181.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    LocalSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    with (
        patch.object(sc_runner, "SessionLocal", LocalSession),
        patch("app.db.session.SessionLocal", LocalSession),
        patch("app.thirdparty.dl302_grpc_client.get_cas_task", side_effect=RuntimeError("task not found")),
        patch("app.thirdparty.dl302_grpc_client.list_cas_task_items", side_effect=RuntimeError("task not found")),
    ):
        queued = start_selfcheck_job(
            include_drive_scan=False,
            include_api_smoke=True,
            include_static=True,
            timeout_seconds=120.0,
            sync_for_test=True,
        )
        job = get_selfcheck_job(queued["job_id"])

    assert job is not None
    assert job["status"] == "completed", f"unexpected status={job['status']} error={job.get('error')} checks={job.get('checks')}"
    assert job["progress"]["stage"] == "done"
    assert job["progress"]["done"] == 11
    assert job["progress"]["total"] == 11
    assert job["summary"]["fail"] == 0
    assert job["summary"]["total"] == 11

    by_name = {c["name"]: c for c in job["checks"]}
    # v2.25.1 / F-150：新增命名冲突巡检（同目录重复集号）
    assert by_name["data.naming_conflicts"]["status"] in ("pass", "warn")
    # v2.26.0 / C：新增 Emby 反向对账（无目标时 skip）
    assert by_name["data.emby_drift"]["status"] in ("pass", "warn", "skip")
    assert by_name["data.three_way_reconcile"]["status"] == "pass"
    assert by_name["data.three_way_reconcile"]["evidence"]["drive_scan_source"] == "not_requested"

    smoke = by_name["api.openapi_get_smoke"]
    assert smoke["status"] == "pass", f"smoke failed: {smoke}"
    assert smoke["evidence"]["tested"] > 100
    assert "skipped" in smoke["evidence"]
    assert smoke["evidence"]["server_errors"] == []

    assert by_name["resources.db_integrity"]["status"] == "pass"

    md = render_selfcheck_markdown(job)
    assert "drive_scan_source" in md
    assert "全部通过" in md
    assert "自检未完成" not in md


def test_r2114_httpx_in_runtime_requirements():
    backend_dir = Path(__file__).resolve().parents[1]
    req_runtime = (backend_dir / "requirements.txt").read_text(encoding="utf-8")
    req_dev = (backend_dir / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "httpx==" in req_runtime
    assert "httpx==" not in req_dev


# ---------------------------------------------------------------------------
# R2-115: 自检异常中断 -> status=failed / stage=aborted / summary.fail>=1 / 报告不自相矛盾
# ---------------------------------------------------------------------------
def test_r2115_selfcheck_exception_sets_aborted_and_fail_summary(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'selfcheck_abort.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    LocalSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("injected selfcheck failure")

    with (
        patch.object(sc_runner, "SessionLocal", LocalSession),
        patch.object(sc_checks, "check_data_three_way_reconcile", side_effect=_boom),
    ):
        queued = start_selfcheck_job(
            include_drive_scan=False,
            include_api_smoke=False,
            include_static=False,
            timeout_seconds=30.0,
            sync_for_test=True,
        )
        job = get_selfcheck_job(queued["job_id"])

    assert job is not None
    assert job["status"] == "failed"
    assert job["progress"]["stage"] == "aborted"
    assert job["progress"]["done"] < job["progress"]["total"]
    assert job["summary"]["fail"] >= 1
    assert any(c["name"] == "runner.error" and c["status"] == "fail" for c in job["checks"])

    md = render_selfcheck_markdown(job)
    assert "自检未完成" in md
    assert "当前所有检查项健康" not in md
    assert "全部通过" not in md


# ---------------------------------------------------------------------------
# R2-116: POST /api/push/test 无订阅时返回 ok=False + 中文引导；订阅后恢复 ok=True，退订后回到 ok=False
# ---------------------------------------------------------------------------
def test_r2116_push_test_empty_returns_false_with_guidance(db_session):
    client = _make_client(db_session)

    # 1. 无订阅 -> HTTP 200, ok=False + 中文引导
    r0 = client.post("/api/push/test", json={})
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["channel"] == "webpush"
    assert d0["ok"] is False
    assert d0["total"] == 0
    assert "当前没有已订阅的浏览器" in d0.get("message", "")

    # 2. 订阅后（mock 真实下发成功）-> ok=True
    ep = "https://fcm.googleapis.com/fcm/send/v2181-r2116-endpoint"
    rs = client.post(
        "/api/push/subscribe",
        json={"endpoint": ep, "keys": {"p256dh": "BGtestP256DH", "auth": "authSecret123"}},
    )
    assert rs.status_code == 200
    assert rs.json()["ok"] is True

    with patch(
        "app.services.webpush.send_webpush_to_all",
        return_value={"channel": "webpush", "ok": True, "total": 1, "sent": 1, "failed": 0, "disabled": 0},
    ):
        r1 = client.post("/api/push/test", json={})
    assert r1.status_code == 200
    assert r1.json()["ok"] is True
    assert r1.json()["sent"] == 1

    # 3. 退订后 -> 回到 ok=False
    ru = client.post("/api/push/unsubscribe", json={"endpoint": ep})
    assert ru.status_code == 200
    assert ru.json()["unsubscribed"] is True

    r2 = client.post("/api/push/test", json={})
    assert r2.status_code == 200
    assert r2.json()["ok"] is False
    assert r2.json()["total"] == 0


# ---------------------------------------------------------------------------
# R2-117: GET/PUT /api/backup/schedule 显式携带 timezone="Asia/Shanghai"
# ---------------------------------------------------------------------------
def test_r2117_backup_schedule_includes_timezone(db_session):
    client = _make_client(db_session)
    r_get = client.get("/api/backup/schedule")
    assert r_get.status_code == 200
    d_get = r_get.json()
    assert d_get["timezone"] == "Asia/Shanghai"

    with patch("app.extensions.runtime.task_scheduler.task_scheduler_manager.apply_backup_schedule_job", return_value=True):
        r_put = client.put("/api/backup/schedule", json={"enabled": True, "hour": 5, "minute": 15, "keep": 7})
    assert r_put.status_code == 200
    d_put = r_put.json()
    assert d_put["timezone"] == "Asia/Shanghai"
    assert d_put["hour"] == 5
    assert d_put["minute"] == 15
