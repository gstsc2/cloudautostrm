"""回归测试：v3 验收全覆盖（AI 兜底 Web 配置 PUT/GET/test/ai-models、审计脱敏、Bug ③ 扫码凭据保存与探测、自定义版本健康接口）。"""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE, TASK_READ, TASK_WRITE
from app.core.version import APP_BRAND, APP_VERSION
from app.db.session import get_db
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.main import app
from app.models.audit_log import AuditLog
from app.models.drive_account import DriveAccount
from app.models.user import User
from app.services.monitor_organize import ai_provider, identify


def _make_client(db_session):
    user = User(id=1, username="admin", email="admin@local.test", hashed_password="x", is_active=True)

    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=user,
            roles=["admin"],
            permissions={TASK_READ, TASK_WRITE, DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE},
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


def test_ai_config_v3_put_get_test_models_priority_and_audit(db_session, monkeypatch):
    # 即使容器环境变量给了 MONITOR_AI_ENABLED=0 + 默认 URL，DB 配置也必须优先于 env（DB > env > 默认）
    monkeypatch.setenv("MONITOR_AI_ENABLED", "0")
    monkeypatch.setenv("MONITOR_AI_BASE_URL", "http://127.0.0.1:8045/v1")
    monkeypatch.setenv("MONITOR_AI_MODEL", "claude-sonnet-5-5-low")
    monkeypatch.delenv("MONITOR_AI_API_KEY", raising=False)
    monkeypatch.delenv("ABV_API_KEY", raising=False)

    client = _make_client(db_session)
    try:
        # 1. DB 未配时回落到 env
        res = client.get("/api/monitor-organize/ai-config")
        assert res.status_code == 200
        body = res.json()
        assert body["enabled"] is False
        assert body["available"] is False
        assert body["source"] == "env"

        # 2. 校验非法 base_url 被拒
        bad_res = client.put("/api/monitor-organize/ai-config", json={"base_url": "ftp://invalid.host"})
        assert bad_res.status_code == 400

        # 3. PUT 保存配置（覆盖 env，API Key 加密落库，立即生效）
        put_res = client.put(
            "/api/monitor-organize/ai-config",
            json={
                "enabled": True,
                "provider_preset": "custom",
                "base_url": "http://192.168.9.117:17863/v1/chat/completions/",
                "model": "cn:glm-5.3-flash",
                "api_key": "sk-secret-test-987654321",
                "timeout": 45,
                "min_confidence": 0.65,
                "max_candidates": 6,
                "extra_prompt": "优先识别国内综艺日期期号",
            },
        )
        assert put_res.status_code == 200
        saved = put_res.json()
        assert saved["enabled"] is True
        assert saved["available"] is True
        assert saved["source"] == "db"
        assert saved["base_url"] == "http://192.168.9.117:17863/v1"
        assert saved["model"] == "cn:glm-5.3-flash"
        assert saved["has_api_key"] is True
        assert saved["api_key_source"] == "db"
        assert saved["updated_at"]
        assert saved["updated_by"] == "admin"
        assert "sk-secret-test-987654321" not in str(saved)
        assert saved["api_key_masked"] == "sk-s****4321"

        # 4. 校验底层密文落库（config_key='ai_provider'，enc:v1: 前缀，无明文）
        raw_val = db_session.execute(
            text("SELECT config_json FROM system_configs WHERE config_key = 'ai_provider'")
        ).scalar_one()
        assert isinstance(raw_val, str) and raw_val.startswith("enc:v1:")
        assert "sk-secret-test-987654321" not in raw_val

        # 5. 校验审计日志写入且不含明文 key
        audit_row = db_session.scalars(
            select(AuditLog).where(AuditLog.action == "monitor_organize.ai_config.update").order_by(AuditLog.id.desc())
        ).first()
        assert audit_row is not None
        assert "sk-secret-test-987654321" not in (audit_row.detail or "")

        # 6. PUT 传 api_key="***" 或空串保持原值
        put_res2 = client.put("/api/monitor-organize/ai-config", json={"model": "cn:deepseek-v4.1-flash", "api_key": "***"})
        assert put_res2.status_code == 200
        assert put_res2.json()["model"] == "cn:deepseek-v4.1-flash"
        assert put_res2.json()["has_api_key"] is True
        assert ai_provider.load_ai_config(db_session).api_key == "sk-secret-test-987654321"

        # 7. 不重启容器，identify/test 立即使用 DB 中的 AI 配置（reason 不再出现「AI 未启用」）
        captured = {}

        def _fake_post(url, headers=None, json=None, timeout=None, **kwargs):
            captured["url"] = url
            captured["auth"] = (headers or {}).get("Authorization")
            captured["payload"] = json
            is_ping = any('{"ping":1}' in m.get("content", "") for m in (json or {}).get("messages", []))

            class _Resp:
                status_code = 200
                text = ""

                def json(self):
                    content = (
                        '{"ping":1}'
                        if is_ping
                        else '{"kind":"movie","title":"沙丘2","tmdb_id":"693134","season":null,"episode":null,"year":2024,"confidence":0.92,"reason":"命中"}'
                    )
                    return {"model": "cn:deepseek-v4.1-flash", "choices": [{"message": {"content": content}}]}

            return _Resp()

        monkeypatch.setattr(ai_provider.requests, "post", _fake_post)
        res_id = identify.identify_file(db_session, file_name="无法识别的孩子.mkv", use_tmdb=False, ai_enabled=True)
        assert res_id.stage == "ai"
        assert res_id.title == "沙丘2"
        assert "AI 未启用" not in (res_id.reason or "")
        assert captured["url"] == "http://192.168.9.117:17863/v1/chat/completions"
        assert captured["auth"] == "Bearer sk-secret-test-987654321"

        # 8. POST /ai-config/test 成功与失败（失败仍返回 HTTP 200 + ok:false + error）
        test_ok = client.post("/api/monitor-organize/ai-config/test", json={})
        assert test_ok.status_code == 200
        assert test_ok.json()["ok"] is True
        assert test_ok.json()["sample"] == '{"ping":1}'
        assert test_ok.json()["error"] is None

        def _fake_post_401(url, headers=None, json=None, timeout=None, **kwargs):
            class _Resp:
                status_code = 401
                reason = "Unauthorized"
                text = "Invalid API key"

            return _Resp()

        monkeypatch.setattr(ai_provider.requests, "post", _fake_post_401)
        test_fail = client.post("/api/monitor-organize/ai-config/test", json={"api_key": "wrong-key"})
        assert test_fail.status_code == 200
        assert test_fail.json()["ok"] is False
        assert "401" in (test_fail.json()["error"] or "")

        # 9. GET /api/monitor-organize/ai-models 拉取模型数组
        def _fake_get(url, headers=None, timeout=None, **kwargs):
            class _Resp:
                status_code = 200

                def json(self):
                    return {"data": [{"id": "cn:glm-5.3-flash"}, {"id": "cn:deepseek-v4.1-flash"}]}

            return _Resp()

        monkeypatch.setattr(ai_provider.requests, "get", _fake_get)
        models_res = client.get("/api/monitor-organize/ai-models")
        assert models_res.status_code == 200
        assert models_res.json()["ok"] is True
        assert models_res.json()["models"] == ["cn:deepseek-v4.1-flash", "cn:glm-5.3-flash"]

        # 10. 关闭 enabled 后，identify_file 静默降级并在 reason 写「AI 未启用」
        off_res = client.put("/api/monitor-organize/ai-config", json={"enabled": False})
        assert off_res.status_code == 200
        assert off_res.json()["available"] is False
        res_off = identify.identify_file(db_session, file_name="无法识别的孩子.mkv", use_tmdb=False, ai_enabled=True)
        assert "AI 未启用" in (res_off.reason or "")
    finally:
        app.dependency_overrides.clear()


def test_bug3_quark_tv_qrcode_credentials_can_save_and_empty_still_400(db_session, monkeypatch):
    """Bug ③ 回归：raw 适配器扫码仅返回 refresh_token/device_id/query_token 时可保存与探测；空表单仍 400。"""
    client = _make_client(db_session)
    try:
        # 1. 夸克 TV 扫码凭据（无 cookie）→ 创建成功，cookie 列非空（kv 回退形态）
        res = client.post(
            "/api/drive-accounts",
            json={
                "name": "quark_tv_test",
                "drive_type": "quark",
                "config": {"refresh_token": "rt_123", "device_id": "dev_456", "query_token": "qt_789"},
            },
        )
        assert res.status_code == 200, res.text
        created = res.json()
        acc = db_session.get(DriveAccount, created["id"])
        assert acc is not None
        assert "refresh_token=rt_123" in (acc.cookie or "")
        assert "device_id=dev_456" in (acc.cookie or "")

        # 反序列化回环：cookie 不应被污染成 refresh_token=...
        deser = AdapterRegistry.deserialize_cookie("quark", acc.cookie)
        assert deser["cookie"] == ""
        assert deser["refresh_token"] == "rt_123"
        assert deser["device_id"] == "dev_456"

        # 2. 模拟 TV refresh_token 校验通过 → QuarkAdapter.init() 激活成功
        monkeypatch.setattr(
            QuarkAdapter,
            "_tv_exchange_token",
            classmethod(lambda cls, *, device_id, value, is_refresh, **_kw: {"refresh_token": "rt_refreshed", "access_token": "at_1"}),
        )
        adapter = QuarkAdapter(cookie=acc.cookie, config=deser)
        assert adapter.cookie == ""  # 绝不把 refresh_token 当浏览器 Cookie 发出去
        info = adapter.init()
        assert info and adapter.is_active is True
        assert adapter.refresh_token == "rt_refreshed"

        # 3. 传统裸 Cookie 回环保持 100% 兼容
        res_ck = client.post(
            "/api/drive-accounts",
            json={"name": "quark_ck_test", "drive_type": "quark", "config": {"cookie": "__puus=xxx; kps=yyy"}},
        )
        assert res_ck.status_code == 200, res_ck.text
        acc_ck = db_session.get(DriveAccount, res_ck.json()["id"])
        assert acc_ck.cookie == "__puus=xxx; kps=yyy"
        roundtrip = AdapterRegistry.serialize_config("quark", AdapterRegistry.deserialize_cookie("quark", acc_ck.cookie))
        assert roundtrip == "__puus=xxx; kps=yyy"

        # 4. 空对象 {} 或仅填路径（无任何凭据）→ 仍然返回 400 DRIVE_ACCOUNT_CONFIG_REQUIRED
        res_empty = client.post("/api/drive-accounts", json={"name": "quark_empty", "drive_type": "quark", "config": {}})
        assert res_empty.status_code == 400
        assert res_empty.json().get("code") == "DRIVE_ACCOUNT_CONFIG_REQUIRED"

        res_path_only = client.post(
            "/api/drive-accounts",
            json={"name": "quark_path_only", "drive_type": "quark", "config": {"lsdir_cache_path": "/"}},
        )
        assert res_path_only.status_code == 400
        assert res_path_only.json().get("code") == "DRIVE_ACCOUNT_CONFIG_REQUIRED"
    finally:
        app.dependency_overrides.clear()


def test_health_reports_custom_cloudautostrm_version(db_session, monkeypatch):
    monkeypatch.delenv("BUILD_TAG", raising=False)
    client = _make_client(db_session)
    try:
        res = client.get("/api/health")
        assert res.status_code == 200
        data = res.json()
        assert data["app"] == APP_BRAND
        assert data["version"] == APP_VERSION
        assert data["build_tag"] == APP_VERSION
    finally:
        app.dependency_overrides.clear()


def test_bug7_execution_files_pagination_and_total_header(db_session):
    from app.models.task_execution import TaskExecution
    from app.services import execution_logs_v2

    db_session.add(TaskExecution(id=9901, task_id=1, status="success"))
    db_session.flush()
    for i in range(5):
        execution_logs_v2.record_task_execution_file(
            db_session,
            execution_id=9901,
            task_id=1,
            origin_name=f"ep0{i + 1}.mkv",
            status="transferred",
        )
    db_session.commit()

    client = _make_client(db_session)
    try:
        res = client.get("/api/infra/task-executions/9901/files?limit=2&offset=1")
        assert res.status_code == 200
        assert res.headers.get("X-Total-Count") == "5"
        rows = res.json()
        assert len(rows) == 2
        assert [r["origin_name"] for r in rows] == ["ep02.mkv", "ep03.mkv"]
    finally:
        app.dependency_overrides.clear()


def test_bug8_no_bare_except_in_backend_app():
    import pathlib, re

    app_dir = pathlib.Path(__file__).resolve().parents[1] / "app"
    hits = []
    for py in app_dir.rglob("*.py"):
        for lineno, line in enumerate(py.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
            if re.match(r"^\s*except\s*:", line):
                hits.append(f"{py.relative_to(app_dir)}:{lineno}")
    assert hits == []
