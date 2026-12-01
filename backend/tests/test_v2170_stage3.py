"""v2.17.0 Stage ③ 回归测试：T13(@long_task) / T14(error_catalog) / T15(datetime AST) / T4(rollback route)。"""

from __future__ import annotations

import json
import pathlib
import re
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps.long_task import long_task
from app.api.router import api_router
from app.api.routes import dl302_settings, library_repair, sync_tasks
from app.core.error_catalog import CATALOG, lookup_error
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.core.security import create_access_token, hash_password
from app.db.base import Base
from app.db.session import get_db
import app.models  # noqa: F401
from app.models.permission import Permission
from app.models.role import Role
from app.models.task import Task
from app.models.user import User
from app.services import task_heartbeat


def test_t13_six_s5_routes_decorated_and_track_writer():
    """T13: 6 条 S5 长任务路由全部挂载 @long_task，执行期 writer_holder 非空，撞锁转 503。"""
    targets = [
        sync_tasks.post_run_sync_task,
        dl302_settings.patch_dl302_config,
        dl302_settings.post_dl302_strm_generate,
        dl302_settings.post_dl302_strm_reconcile,
        library_repair.post_preview,
        library_repair.post_apply,
    ]
    for fn in targets:
        assert getattr(fn, "__long_task_managed__", False) is True, f"{fn.__name__} 未挂载 @long_task"

    task_heartbeat.clear_all_heartbeats()
    seen_holder: dict[str, object] = {}

    @long_task(module="dl302_strm", action="unit_test_task", record_oplog=False)
    def _sample_ok():
        seen_holder["holder"] = task_heartbeat.snapshot_writer_holder()
        seen_holder["active"] = task_heartbeat.snapshot_active_tasks()["active_count"]
        return {"ok": True}

    assert _sample_ok() == {"ok": True}
    assert isinstance(seen_holder["holder"], dict)
    assert seen_holder["holder"]["module"] == "dl302_strm"
    assert int(seen_holder["active"]) >= 1
    assert task_heartbeat.snapshot_writer_holder() is None

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(Exception, http_error_handler)

    @app.post("/boom-lock")
    @long_task(module="library_repair", action="apply", record_oplog=False)
    def _boom_lock():
        raise OperationalError("UPDATE x", {}, Exception("database is locked"))

    with TestClient(app) as client:
        resp = client.post("/boom-lock")
        assert resp.status_code == 503
        assert resp.json()["code"] == "DB_BUSY"
        assert resp.headers.get("retry-after") is not None


def test_t14_error_catalog_coverage_at_least_95_percent_and_unknown_fallback():
    """T14: 错误目录覆盖后端全部 code 的 ≥95%；未知 code 返回人话兜底且不 500。"""
    app_root = pathlib.Path(__file__).resolve().parents[1] / "app"
    pat = re.compile(
        r'(?:code\s*=\s*|bad_request\(\s*|unauthorized\(\s*|forbidden\(\s*|not_found\(\s*|conflict\(\s*|ApiError\(\s*)["\']([A-Z][A-Z0-9_]{2,})["\']'
    )
    all_codes: set[str] = set()
    for p in app_root.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        for m in pat.finditer(text):
            all_codes.add(m.group(1))
    covered = [c for c in all_codes if c in CATALOG]
    ratio = len(covered) / max(1, len(all_codes))
    missing = sorted(all_codes - set(CATALOG.keys()))
    assert ratio >= 0.95, f"错误目录覆盖率 {ratio:.1%} < 95%，缺失：{missing[:20]}"

    # 未知 code 回退测试
    fb = lookup_error("TOTALLY_UNKNOWN_XYZ_999")
    assert fb["unknown"] is True
    assert "TOTALLY_UNKNOWN_XYZ_999" in fb["message"]
    assert fb["hint"]

    # 路由 GET /api/errors/catalog 与未知 code ApiError 不 500
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(api_router, prefix="/api")

    @app.get("/api/test-unknown-err")
    def _raise_unknown():
        raise ApiError(code="NONEXISTENT_CODE_42", message="", http_status=400)

    with TestClient(app) as client:
        r1 = client.get("/api/errors/catalog")
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["count"] >= len(all_codes)
        assert "DB_BUSY" in body1["items"]
        assert "DRIVE_ACCOUNT_INACTIVE" in body1["items"]

        r2 = client.get("/api/test-unknown-err")
        assert r2.status_code == 400
        body2 = r2.json()
        assert body2["code"] == "NONEXISTENT_CODE_42"
        assert "NONEXISTENT_CODE_42" in body2["message"]
        assert body2["hint"]


def test_t4_shareurl_rollback_route():
    """T4: POST /api/tasks/{id}/shareurl/rollback 恢复换链前的旧主链。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    old_url = "https://pan.quark.cn/s/c9a1e7d398af"
    new_url = "https://pan.quark.cn/s/8a68b43411ea"
    with Session() as db:
        role = Role(name="admin", description="admin")
        codes: list[str] = []
        for c, d in PERMISSIONS_SEED:
            p = Permission(code=c, name=d, description=d)
            db.add(p)
            role.permissions.append(p)
            codes.append(c)
        db.add(role)
        user = User(
            username="rb_admin",
            email="rb_admin@example.test",
            hashed_password=hash_password("StrongPass123!"),
            is_active=True,
        )
        user.roles.append(role)
        db.add(user)
        task = Task(
            task_uid="rb-task-1",
            taskname="后会友期",
            task_type="drama",
            shareurl=new_url,
            shareurl_list_json=json.dumps([{"url": new_url, "status": "ok"}, {"url": old_url, "status": "ok"}]),
            savepath="/转存目录/后会友期",
            enabled=True,
            extra_json=json.dumps(
                {"auto_search": {"last_switch_diff": {"old": {"shareurl": old_url}, "new": {"shareurl": new_url}}}},
                ensure_ascii=False,
            ),
        )
        db.add(task)
        db.commit()
        token = create_access_token(subject=str(user.id), permissions=codes)
        tid = int(task.id)

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        with Session() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as client:
        resp = client.post(f"/api/tasks/{tid}/shareurl/rollback", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["shareurl"] == old_url
    engine.dispose()


def test_t15_bare_datetime_ast_check_zero_violations():
    """T15: 路由层无裸 str(datetime) 输出。"""
    scripts_dir = pathlib.Path(__file__).resolve().parents[1] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import check_static_f823

    app_root = pathlib.Path(__file__).resolve().parents[1] / "app"
    issues = check_static_f823.find_bare_datetime_stringify(app_root)
    assert issues == [], f"发现裸 str(datetime): {issues}"
