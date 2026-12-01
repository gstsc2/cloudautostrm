"""`/api/media-targets` 路由测试：CRUD、token 脱敏、测试连接 / 刷新的留痕与失败不 500。

插件类一律用 monkeypatch 替换（`refresh_service.build_plugin`），保证测试不真的发 HTTP 请求，
但仍然走「构造插件 → 调 refresh/probe → 写 MediaRefreshLog → 更新 last_*」这条真实代码路径。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.deps import CurrentUser, get_current_user
from app.db.base import Base
from app.db.session import get_db
from app.main import app as fastapi_app
from app.models.media_post import ExternalMediaTarget, MediaRefreshLog
from app.services.media_post import refresh as refresh_service
import app.models  # noqa: F401  确保所有模型都注册到 Base.metadata

PERMS = {
    "user:read",
    "role:read",
    "permission:read",
    "task:read",
    "task:write",
    "task:run",
    "audit:read",
}


class _FakeUser:
    id = 1
    username = "admin"
    email = "admin@example.com"
    is_active = True


@pytest.fixture()
def app_env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def _get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    fastapi_app.dependency_overrides[get_db] = _get_db
    fastapi_app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user=_FakeUser(), roles=["admin"], permissions=PERMS
    )
    try:
        yield TestClient(fastapi_app), TestingSession
    finally:
        fastapi_app.dependency_overrides.clear()
        engine.dispose()


def _create(client, **overrides):
    body = {
        "name": "老师-Emby",
        "kind": "emby",
        "url": "http://192.168.1.50:15295",
        "token": "secret-token-abc",
        "library_id_or_path": "4",
        "enabled": True,
    }
    body.update(overrides)
    resp = client.post("/api/media-targets", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------- CRUD


def test_crud_and_token_masking(app_env):
    client, TestingSession = app_env
    created = _create(client)
    assert created["token"] == "***"  # 出参脱敏
    assert created["kind"] == "emby"
    assert created["enabled"] is True
    assert created["last_test_ok"] is None

    listed = client.get("/api/media-targets").json()
    assert len(listed) == 1
    assert listed[0]["token"] == "***"

    patched = client.patch(f"/api/media-targets/{created['id']}", json={"name": "老师-Emby-改"})
    assert patched.status_code == 200
    assert patched.json()["name"] == "老师-Emby-改"
    assert patched.json()["token"] == "***"

    # 库里的 token 仍是原文（只脱敏出参，不动存储）
    with TestingSession() as db:
        row = db.execute(select(ExternalMediaTarget)).scalars().one()
        assert row.token == "secret-token-abc"

    deleted = client.delete(f"/api/media-targets/{created['id']}")
    assert deleted.status_code == 200
    assert client.get("/api/media-targets").json() == []


def test_patch_token_rules(app_env):
    client, TestingSession = app_env
    created = _create(client)
    target_id = created["id"]

    # 传 `***` = 保持原 token
    client.patch(f"/api/media-targets/{target_id}", json={"token": "***"})
    with TestingSession() as db:
        assert db.execute(select(ExternalMediaTarget)).scalars().one().token == "secret-token-abc"

    # 传真实值 = 覆盖
    client.patch(f"/api/media-targets/{target_id}", json={"token": "new-token"})
    with TestingSession() as db:
        assert db.execute(select(ExternalMediaTarget)).scalars().one().token == "new-token"

    # 省略 token = 不动
    client.patch(f"/api/media-targets/{target_id}", json={"enabled": False})
    with TestingSession() as db:
        row = db.execute(select(ExternalMediaTarget)).scalars().one()
        assert row.token == "new-token"
        assert row.enabled is False


def test_unknown_target_returns_404(app_env):
    client, _ = app_env
    assert client.patch("/api/media-targets/999", json={"name": "x"}).status_code == 404
    assert client.delete("/api/media-targets/999").status_code == 404
    assert client.post("/api/media-targets/999/test").status_code == 404
    assert client.post("/api/media-targets/999/refresh", json={}).status_code == 404
    assert client.get("/api/media-targets/999/logs").status_code == 404


def test_create_rejects_bad_kind(app_env):
    client, _ = app_env
    resp = client.post("/api/media-targets", json={"name": "x", "kind": "jellyfin", "url": "http://a"})
    assert resp.status_code == 422  # Pydantic Literal 直接拦掉
    resp2 = client.post("/api/media-targets", json={"name": "", "kind": "emby", "url": "http://a"})
    assert resp2.status_code == 422


# ---------------------------------------------------------------- 测试连接


class _FakePlugin:
    is_active = True

    def __init__(self, refresh_result=True):
        self.refresh_result = refresh_result
        self.refresh_calls: list[str] = []

    def refresh(self, path):
        self.refresh_calls.append(path)
        return self.refresh_result


def test_test_endpoint_writes_log(app_env, monkeypatch):
    client, TestingSession = app_env
    created = _create(client)
    monkeypatch.setattr(refresh_service, "build_plugin", lambda target: _FakePlugin())

    resp = client.post(f"/api/media-targets/{created['id']}/test")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["kind"] == "emby"

    with TestingSession() as db:
        target = db.get(ExternalMediaTarget, created["id"])
        assert target.last_test_ok is True
        assert target.last_test_at is not None
        logs = db.execute(select(MediaRefreshLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].trigger == "manual"
        assert logs[0].success is True
        assert logs[0].kind == "emby"

    logs_resp = client.get(f"/api/media-targets/{created['id']}/logs?limit=10")
    assert logs_resp.status_code == 200
    payload = logs_resp.json()
    assert len(payload) == 1
    assert payload[0]["success"] is True
    assert payload[0]["trigger"] == "manual"


def test_test_endpoint_translates_plugin_exception(app_env, monkeypatch):
    client, TestingSession = app_env
    created = _create(client)

    def boom(target):
        raise RuntimeError("插件炸了")

    monkeypatch.setattr(refresh_service, "build_plugin", boom)
    resp = client.post(f"/api/media-targets/{created['id']}/test")
    assert resp.status_code == 200  # 不 500
    assert resp.json()["ok"] is False
    assert "插件炸了" in resp.json()["message"]

    with TestingSession() as db:
        target = db.get(ExternalMediaTarget, created["id"])
        assert target.last_test_ok is False
        assert "插件炸了" in (target.last_error or "")
        assert db.execute(select(MediaRefreshLog)).scalars().one().success is False


def test_test_endpoint_reports_inactive_plugin(app_env, monkeypatch):
    client, _ = app_env
    created = _create(client)

    class _Inactive:
        is_active = False

    monkeypatch.setattr(refresh_service, "build_plugin", lambda target: _Inactive())
    resp = client.post(f"/api/media-targets/{created['id']}/test")
    assert resp.status_code == 200
    assert resp.json()["ok"] is False


def test_missing_token_fails_without_network(app_env):
    client, _ = app_env
    created = _create(client, token=None)
    resp = client.post(f"/api/media-targets/{created['id']}/test")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "token" in (body["message"] or "").lower()


# ---------------------------------------------------------------- 刷新


def test_refresh_endpoint_calls_plugin_and_logs(app_env, monkeypatch):
    client, TestingSession = app_env
    created = _create(client)
    fake = _FakePlugin(refresh_result=True)
    monkeypatch.setattr(refresh_service, "build_plugin", lambda target: fake)

    resp = client.post(f"/api/media-targets/{created['id']}/refresh", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert fake.refresh_calls == ["4"]  # Emby 用 library_id_or_path 当 item id
    assert body["detail"]["emby_id"] == "4"

    with TestingSession() as db:
        logs = db.execute(select(MediaRefreshLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].trigger == "manual"
        assert logs[0].success is True


def test_refresh_endpoint_failure_sets_last_error(app_env, monkeypatch):
    client, TestingSession = app_env
    created = _create(client)
    fake = _FakePlugin(refresh_result=False)
    monkeypatch.setattr(refresh_service, "build_plugin", lambda target: fake)

    resp = client.post(f"/api/media-targets/{created['id']}/refresh", json={})
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    with TestingSession() as db:
        target = db.get(ExternalMediaTarget, created["id"])
        assert target.last_error
        assert db.execute(select(MediaRefreshLog)).scalars().one().success is False


def test_refresh_plex_maps_paths_with_prefix(app_env, monkeypatch):
    client, TestingSession = app_env
    created = _create(
        client,
        name="小猫-Plex",
        kind="plex",
        url="http://192.168.1.50:32400",
        token="plex-token",
        library_id_or_path="/media/tv/默认",
        path_prefix="/quark",
    )
    fake = _FakePlugin(refresh_result=True)
    monkeypatch.setattr(refresh_service, "build_plugin", lambda target: fake)

    resp = client.post(
        f"/api/media-targets/{created['id']}/refresh",
        json={"paths": ["/media/tv/新剧"]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True
    assert fake.refresh_calls == ["/quark/media/tv/新剧"]
    assert resp.json()["detail"]["path_prefix"] == "/quark"


def test_refresh_without_library_id_reports_config_error(app_env, monkeypatch):
    client, _ = app_env
    created = _create(client, library_id_or_path=None)
    fake = _FakePlugin(refresh_result=True)
    monkeypatch.setattr(refresh_service, "build_plugin", lambda target: fake)
    resp = client.post(f"/api/media-targets/{created['id']}/refresh", json={})
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert "library_id_or_path" in resp.json()["message"]
    assert fake.refresh_calls == []


def test_logs_limit_is_applied(app_env, monkeypatch):
    client, TestingSession = app_env
    created = _create(client)
    monkeypatch.setattr(refresh_service, "build_plugin", lambda target: _FakePlugin())
    for _ in range(5):
        assert client.post(f"/api/media-targets/{created['id']}/test").status_code == 200

    assert len(client.get(f"/api/media-targets/{created['id']}/logs?limit=2").json()) == 2
    assert len(client.get(f"/api/media-targets/{created['id']}/logs").json()) == 5

    with TestingSession() as db:
        assert len(db.execute(select(MediaRefreshLog)).scalars().all()) == 5


def test_permissions_are_enforced(app_env):
    """读要 task:read，写要 task:write（不新造权限）。"""
    client, _ = app_env
    fastapi_app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user=_FakeUser(), roles=["viewer"], permissions={"task:read"}
    )
    assert client.get("/api/media-targets").status_code == 200
    resp = client.post(
        "/api/media-targets",
        json={"name": "x", "kind": "emby", "url": "http://192.168.1.50:1", "token": "t"},
    )
    assert resp.status_code == 403, resp.text

    fastapi_app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user=_FakeUser(), roles=[], permissions=set()
    )
    assert client.get("/api/media-targets").status_code == 403


def test_openapi_exposes_expected_paths(app_env):
    client, _ = app_env
    paths = client.get("/api/openapi.json").json()["paths"]
    for path in (
        "/api/media-targets",
        "/api/media-targets/{target_id}",
        "/api/media-targets/{target_id}/test",
        "/api/media-targets/{target_id}/refresh",
        "/api/media-targets/{target_id}/logs",
    ):
        assert path in paths, sorted(paths)
    assert "get" in paths["/api/media-targets"]
    assert "post" in paths["/api/media-targets"]
    assert "patch" in paths["/api/media-targets/{target_id}"]
    assert "delete" in paths["/api/media-targets/{target_id}"]


def test_patch_empty_token_keeps_existing(app_env):
    """前端「留空不修改」：token 传空串不能把真 token 清掉。"""
    client, TestingSession = app_env
    created = _create(client)
    resp = client.patch(f"/api/media-targets/{created['id']}", json={"token": ""})
    assert resp.status_code == 200
    with TestingSession() as db:
        assert db.execute(select(ExternalMediaTarget)).scalars().one().token == "secret-token-abc"
