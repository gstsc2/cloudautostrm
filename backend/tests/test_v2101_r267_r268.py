"""v2.10.1 定向回归测试：R2-67（工作流正常执行无 UnboundLocalError + 全仓 F823 静态检查）+ R2-68（TMDB 系统探针解密读取 has_api_key）。"""

from __future__ import annotations

from pathlib import Path
import uuid

from fastapi.testclient import TestClient

from app.core.security import create_access_token
from app.db.session import SessionLocal
from app.main import app
from app.models.operation_log import OperationLog
from app.models.tmdb_setting import TMDBSetting
from app.models.user import User
from app.models.workflow import Workflow
from app.services import tmdb_settings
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


def test_r2_67_normal_workflow_run_succeeds_without_unbound_local(db_session, monkeypatch) -> None:
    """R2-67: 工作流走正常（未超时）路径执行完毕，成功落库 finished_at/summary 与 operation_logs，不抛 UnboundLocalError。"""
    monkeypatch.setitem(wf_modules.MODULE_HANDLERS, "_test_ok_step", lambda step_db, cfg, ctx: {"ok": True, "message": "done"})
    wf = Workflow(
        uid=uuid.uuid4().hex,
        name="正常三步测试工作流",
        enabled=True,
        trigger_type="manual",
        on_failure="stop",
        steps_json=(
            '[{"module":"_test_ok_step","name":"步骤1","enabled":true,"config":{}},'
            '{"module":"_test_ok_step","name":"步骤2","enabled":true,"config":{}},'
            '{"module":"_test_ok_step","name":"步骤3","enabled":true,"config":{}}]'
        ),
    )
    db_session.add(wf)
    db_session.commit()

    run = wf_engine.run_workflow(db_session, wf, trigger_source="manual")
    assert run.status == "success"
    assert run.finished_at is not None
    assert "成功 3 / 跳过 0 / 失败 0" in str(run.summary or "")

    oplog = (
        db_session.query(OperationLog)
        .filter(OperationLog.module == "workflow", OperationLog.action == "run:manual", OperationLog.target_id == str(wf.id))
        .order_by(OperationLog.id.desc())
        .first()
    )
    assert oplog is not None
    assert oplog.status == "success"


def test_r2_67_static_f823_zero_conditional_shadow_imports() -> None:
    """R2-67: 全仓 backend/app 不允许存在条件分支局部 import 遮蔽模块级符号（F823）。"""
    import importlib.util

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "check_static_f823.py"
    spec = importlib.util.spec_from_file_location("check_static_f823", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    issues = mod.find_conditional_shadow_imports(Path(__file__).resolve().parents[1] / "app")
    assert issues == [], f"发现 F823 遮蔽隐患: {issues}"


def test_r2_68_health_probe_reads_encrypted_tmdb_config(monkeypatch) -> None:
    """R2-68 + R2-77: /api/health/probes 解密读取 tmdb_settings.config_json.api_key 并做真实探活，修改后无需重启立即生效。"""
    from app.api.routes import health as health_route

    health_route.clear_tmdb_probe_cache()
    monkeypatch.setattr(health_route, "_probe_tmdb_connectivity", lambda api_key, timeout=3.0: (True, 25, "连接正常"))
    headers = _admin_headers()
    client = TestClient(app)

    with SessionLocal() as db:
        row = tmdb_settings.get_or_create_tmdb_setting(db)
        orig_json = row.config_json
        db.commit()

    try:
        # 1. 配置真实 API Key → 探针立刻返回 ok=True
        with SessionLocal() as db:
            tmdb_settings.update_tmdb_setting(db, payload={"api_key": "test-tmdb-key-r268"})
            db.commit()
        r1 = client.get("/api/health/probes", headers=headers)
        assert r1.status_code == 200, r1.text
        p1 = next(p for p in r1.json()["probes"] if p["key"] == "tmdb")
        assert p1["ok"] is True
        assert "API Key" in p1["message"]

        # 2. 清空 config_json 里的 api_key（不重启）→ 探针立刻返回 ok=False
        with SessionLocal() as db:
            row = tmdb_settings.get_or_create_tmdb_setting(db)
            row.config_json = '{"language": "zh-CN"}'
            db.commit()
        r2 = client.get("/api/health/probes", headers=headers)
        assert r2.status_code == 200, r2.text
        p2 = next(p for p in r2.json()["probes"] if p["key"] == "tmdb")
        assert p2["ok"] is False
        assert p2["message"] == "未配置 TMDB API Key"
    finally:
        with SessionLocal() as db:
            row = db.query(TMDBSetting).order_by(TMDBSetting.id.asc()).first()
            if row is not None:
                row.config_json = orig_json
                db.commit()
